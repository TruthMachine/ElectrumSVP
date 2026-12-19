# Verification cache startup

ElectrumSVP 0.3.0 loads and validates headers after selecting a profile and skips the
remote check in offline mode. The proof cache uses that profile's `cache` directory.
Importing the entry point or Qt modules before a profile is selected leaves the
default profile untouched. The verification cache never falls back to another profile.
