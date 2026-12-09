"""
Generates a Telegram session string securely using Kurigram (Pyrogram fork).
"""

from __future__ import annotations

import asyncio
import sys
import warnings

from pyrogram import Client

if sys.platform == "win32":
    # Kurigram requires the selector loop on Windows (proactor lacks
    # subprocess pipe support it relies on). Both APIs are deprecated
    # in 3.14+ but still present; use them deliberately and quietly.
    # When they are removed (3.16), getattr yields None and the
    # platform default takes over.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        POLICY = getattr(asyncio, "WindowsSelectorEventLoopPolicy", None)
        if POLICY is not None:
            asyncio.set_event_loop_policy(POLICY())


async def main(api_id: int, api_hash: str) -> None:
    """
    Main asynchronous function to authenticate and export the session string.
    """
    async with Client("my_account", api_id=api_id, api_hash=api_hash, in_memory=True) as app:
        print("\n\n====================================================")
        print("YOUR SESSION STRING (KEEP IT SECRET!):")
        print(await app.export_session_string())
        print("====================================================\n\n")


def run_generator() -> None:
    """Executes the session generator flow."""
    print("====================================================")
    print("Telegram Session Generator")
    print("====================================================\n")

    try:
        try:
            api_id = int(input("Enter your Telegram API_ID: "))
            api_hash = input("Enter your Telegram API_HASH: ")
        except ValueError:
            print("\n[ERROR] API_ID must be an integer!")
            sys.exit(1)
        except EOFError:
            print("\n[ERROR] Input closed before credentials were provided.")
            sys.exit(1)
        # asyncio.run owns the loop lifecycle (create/run/close), so
        # no manual loop management can leak across invocations.
        asyncio.run(main(api_id, api_hash))
    except Exception as err:
        print(f"\n[ERROR] Login failed: {err}")
        sys.exit(1)
    finally:
        try:
            input("\nPress Enter to exit...")
        except EOFError:
            pass


if __name__ == "__main__":
    run_generator()
