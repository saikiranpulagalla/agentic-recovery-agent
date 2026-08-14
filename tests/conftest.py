import os


# The application is imported by test modules; production defaults intentionally
# require credentials unless this loopback-only development escape hatch is explicit.
os.environ.setdefault("RECOVERY_AGENT_ALLOW_UNAUTHENTICATED_LOCAL", "true")
