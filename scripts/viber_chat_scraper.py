#!/usr/bin/env python3
"""
Viber Chat Scraper — reads your local Viber database and summarizes
conversations using the Claude API.

Usage:
    python viber_chat_scraper.py
    python viber_chat_scraper.py --db /path/to/viber.db
    python viber_chat_scraper.py --contact "Alice" --prompt "Summarize the key decisions"
    python viber_chat_scraper.py --list-contacts
"""

import argparse
import os
import platform
import sqlite3
import sys
from datetime import datetime
from pathlib import Path


def find_viber_db() -> Path | None:
    """Locate the Viber database on the current platform."""
    system = platform.system()
    candidates: list[Path] = []

    if system == "Windows":
        base = Path(os.environ.get("APPDATA", ""))
        if base.exists():
            for phone_dir in (base / "ViberPC").glob("*"):
                candidates.append(phone_dir / "viber.db")

    elif system == "Darwin":  # macOS
        candidates = [
            Path.home() / "Library" / "Application Support" / "Viber" / "viber.db"
        ]

    else:  # Linux
        base = Path.home() / ".ViberPC"
        if base.exists():
            for phone_dir in base.glob("*"):
                candidates.append(phone_dir / "viber.db")
        # Flatpak installation
        flatpak_base = Path.home() / ".var" / "app" / "com.viber.Viber" / "data" / "ViberPC"
        if flatpak_base.exists():
            for phone_dir in flatpak_base.glob("*"):
                candidates.append(phone_dir / "viber.db")

    for path in candidates:
        if path.exists():
            return path
    return None


def open_db(db_path: Path) -> sqlite3.Connection:
    """Open Viber DB read-only."""
    uri = f"file:{db_path}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.OperationalError as e:
        # Viber may have the DB locked while running — copy it first
        import shutil, tempfile
        tmp = Path(tempfile.mktemp(suffix=".db"))
        shutil.copy2(db_path, tmp)
        conn = sqlite3.connect(str(tmp))
        conn.row_factory = sqlite3.Row
        return conn


def list_contacts(conn: sqlite3.Connection) -> list[dict]:
    """Return all contacts/chats with message counts."""
    query = """
        SELECT
            c.ConversationID,
            c.Name          AS chat_name,
            p.Name          AS contact_name,
            p.Number        AS phone,
            COUNT(m.MessageID) AS message_count,
            MAX(m.TimeStamp)   AS last_message_ts
        FROM Conversations c
        LEFT JOIN ChatRelation cr ON cr.ChatID = c.ConversationID
        LEFT JOIN PhoneBook p    ON p.ContactID = cr.ContactID
        LEFT JOIN Messages m     ON m.ConversationID = c.ConversationID
        GROUP BY c.ConversationID
        ORDER BY last_message_ts DESC
    """
    try:
        rows = conn.execute(query).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.OperationalError:
        # Older Viber schema fallback
        query_simple = """
            SELECT
                c.ConversationID,
                c.Name AS chat_name,
                NULL   AS contact_name,
                NULL   AS phone,
                COUNT(m.MessageID) AS message_count,
                MAX(m.TimeStamp)   AS last_message_ts
            FROM Conversations c
            LEFT JOIN Messages m ON m.ConversationID = c.ConversationID
            GROUP BY c.ConversationID
            ORDER BY last_message_ts DESC
        """
        rows = conn.execute(query_simple).fetchall()
        return [dict(r) for r in rows]


def get_messages(conn: sqlite3.Connection, conversation_id: int, limit: int = 2000) -> list[dict]:
    """Fetch messages for a conversation, newest-last."""
    query = """
        SELECT
            m.MessageID,
            m.TimeStamp,
            m.Body,
            m.Type,
            COALESCE(p.Name, m.SenderID, 'Me') AS sender_name
        FROM Messages m
        LEFT JOIN PhoneBook p ON p.Number = m.SenderID
        WHERE m.ConversationID = ?
          AND m.Body IS NOT NULL
          AND m.Body != ''
        ORDER BY m.TimeStamp ASC
        LIMIT ?
    """
    try:
        rows = conn.execute(query, (conversation_id, limit)).fetchall()
    except sqlite3.OperationalError:
        # Minimal fallback
        query_simple = """
            SELECT
                m.MessageID,
                m.TimeStamp,
                m.Body,
                m.Type,
                COALESCE(m.SenderID, 'Me') AS sender_name
            FROM Messages m
            WHERE m.ConversationID = ?
              AND m.Body IS NOT NULL
              AND m.Body != ''
            ORDER BY m.TimeStamp ASC
            LIMIT ?
        """
        rows = conn.execute(query_simple, (conversation_id, limit)).fetchall()
    return [dict(r) for r in rows]


def format_messages(messages: list[dict]) -> str:
    """Format messages into a readable transcript."""
    lines = []
    for msg in messages:
        ts = msg.get("TimeStamp", 0)
        if ts:
            # Viber stores timestamps in milliseconds
            try:
                dt = datetime.fromtimestamp(int(ts) / 1000)
                date_str = dt.strftime("%Y-%m-%d %H:%M")
            except (ValueError, OSError):
                date_str = str(ts)
        else:
            date_str = "unknown time"

        sender = msg.get("sender_name") or "Unknown"
        body = (msg.get("Body") or "").strip()

        if body:
            lines.append(f"[{date_str}] {sender}: {body}")

    return "\n".join(lines)


def find_conversation(contacts: list[dict], search: str) -> dict | None:
    """Find the best-matching conversation by name or phone."""
    search_lower = search.lower()
    for c in contacts:
        chat_name = (c.get("chat_name") or "").lower()
        contact_name = (c.get("contact_name") or "").lower()
        phone = (c.get("phone") or "").lower()
        if (search_lower in chat_name or search_lower in contact_name
                or search_lower in phone):
            return c
    return None


def summarize_with_claude(transcript: str, user_prompt: str, contact_name: str) -> None:
    """Stream a summary of the conversation from Claude."""
    import anthropic

    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        print("Error: ANTHROPIC_API_KEY environment variable is not set.", file=sys.stderr)
        sys.exit(1)

    client = anthropic.Anthropic(api_key=api_key)

    system_prompt = (
        "You are a helpful assistant that analyzes conversation transcripts. "
        "You receive a Viber chat history and answer questions about it clearly and concisely. "
        "When summarizing, capture key topics, decisions, action items, and important moments. "
        "Always be factual — only reference what is in the transcript."
    )

    user_message = (
        f"The following is a Viber chat transcript with/about: {contact_name}\n\n"
        f"<transcript>\n{transcript}\n</transcript>\n\n"
        f"User request: {user_prompt}"
    )

    print(f"\nSummarizing conversation with: {contact_name}")
    print(f"Prompt: {user_prompt}")
    print("-" * 60)

    # Use prompt caching for the (potentially large) transcript
    with client.messages.stream(
        model="claude-opus-4-7",
        max_tokens=4096,
        thinking={"type": "adaptive"},
        system=[
            {
                "type": "text",
                "text": system_prompt,
                "cache_control": {"type": "ephemeral"},
            }
        ],
        messages=[
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": user_message,
                        "cache_control": {"type": "ephemeral"},
                    }
                ],
            }
        ],
    ) as stream:
        for event in stream:
            if hasattr(event, "type"):
                if event.type == "content_block_delta":
                    delta = event.delta
                    if hasattr(delta, "text"):
                        print(delta.text, end="", flush=True)
                    elif hasattr(delta, "thinking"):
                        # Show thinking indicator but not full reasoning
                        pass

    final = stream.get_final_message()
    print()  # newline after streaming output
    print("-" * 60)
    usage = final.usage
    print(
        f"Tokens — input: {usage.input_tokens}, output: {usage.output_tokens}"
        + (f", cached: {usage.cache_read_input_tokens}" if usage.cache_read_input_tokens else "")
    )


def print_contacts_table(contacts: list[dict]) -> None:
    """Pretty-print available conversations."""
    print(f"\n{'#':<4} {'Name':<35} {'Messages':>8}  {'Last Active':<20}")
    print("-" * 75)
    for i, c in enumerate(contacts[:50], 1):
        name = c.get("contact_name") or c.get("chat_name") or "(unknown)"
        name = name[:34]
        count = c.get("message_count") or 0
        ts = c.get("last_message_ts")
        if ts:
            try:
                dt = datetime.fromtimestamp(int(ts) / 1000)
                last = dt.strftime("%Y-%m-%d %H:%M")
            except Exception:
                last = str(ts)
        else:
            last = "—"
        print(f"{i:<4} {name:<35} {count:>8}  {last:<20}")


def interactive_select(contacts: list[dict]) -> dict | None:
    """Prompt user to pick a conversation interactively."""
    print_contacts_table(contacts)
    print()
    try:
        choice = input("Enter contact name (or number from list): ").strip()
    except (EOFError, KeyboardInterrupt):
        return None

    if choice.isdigit():
        idx = int(choice) - 1
        if 0 <= idx < len(contacts):
            return contacts[idx]
        print("Invalid number.", file=sys.stderr)
        return None

    match = find_conversation(contacts, choice)
    if not match:
        print(f"No conversation found matching '{choice}'.", file=sys.stderr)
    return match


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Viber chat scraper — summarize conversations with Claude"
    )
    parser.add_argument("--db", metavar="PATH", help="Path to viber.db (auto-detected if omitted)")
    parser.add_argument("--contact", metavar="NAME", help="Contact or chat name to summarize")
    parser.add_argument(
        "--prompt",
        metavar="PROMPT",
        default="Give me a concise summary of this conversation, highlighting key topics, decisions, and any action items.",
        help="Question or instruction for Claude",
    )
    parser.add_argument("--limit", type=int, default=2000, help="Max messages to load (default: 2000)")
    parser.add_argument("--list-contacts", action="store_true", help="List available conversations and exit")
    parser.add_argument("--show-transcript", action="store_true", help="Print the raw transcript before summarizing")
    args = parser.parse_args()

    # Locate database
    if args.db:
        db_path = Path(args.db)
        if not db_path.exists():
            print(f"Error: database not found at {db_path}", file=sys.stderr)
            sys.exit(1)
    else:
        db_path = find_viber_db()
        if not db_path:
            print(
                "Error: could not auto-detect viber.db.\n"
                "Viber must be installed and have been run at least once.\n"
                "Use --db /path/to/viber.db to specify the path manually.",
                file=sys.stderr,
            )
            sys.exit(1)
        print(f"Found Viber database: {db_path}")

    conn = open_db(db_path)

    contacts = list_contacts(conn)
    if not contacts:
        print("No conversations found in the database.", file=sys.stderr)
        sys.exit(1)

    if args.list_contacts:
        print_contacts_table(contacts)
        return

    # Select conversation
    if args.contact:
        selected = find_conversation(contacts, args.contact)
        if not selected:
            print(f"No conversation found matching '{args.contact}'.", file=sys.stderr)
            print("Use --list-contacts to see available chats.")
            sys.exit(1)
    else:
        selected = interactive_select(contacts)
        if not selected:
            sys.exit(0)

    contact_label = (
        selected.get("contact_name")
        or selected.get("chat_name")
        or f"conversation #{selected['ConversationID']}"
    )

    # Load messages
    messages = get_messages(conn, selected["ConversationID"], limit=args.limit)
    conn.close()

    if not messages:
        print(f"No text messages found in the conversation with {contact_label}.")
        sys.exit(0)

    print(f"Loaded {len(messages)} messages from conversation with {contact_label}")

    transcript = format_messages(messages)

    if args.show_transcript:
        print("\n--- Transcript ---")
        print(transcript)
        print("--- End ---\n")

    summarize_with_claude(transcript, args.prompt, contact_label)


if __name__ == "__main__":
    main()
