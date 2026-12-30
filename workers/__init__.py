"""Background workers for the TeleFlow SaaS layer (single-server, no Redis).

Every worker is a plain asyncio task started once from bot.py, derives its
state from the database (so restarts are safe) and never lets one tenant's
error stop the others.
"""
