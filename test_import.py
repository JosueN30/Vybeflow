#!/usr/bin/env python
import traceback

print("Testing imports...")

try:
    print("Importing Flask...")
    print("  ✓ Flask OK")
except Exception as e:
    print(f"  ✗ Flask error: {e}")
    traceback.print_exc()

try:
    print("Importing SQLAlchemy...")
    print("  ✓ SQLAlchemy OK")
except Exception as e:
    print(f"  ✗ SQLAlchemy error: {e}")
    traceback.print_exc()

try:
    print("Importing app...")
    import app
    print("  ✓ app.py OK")
    print(f"  App instance: {app.app}")
except Exception as e:
    print(f"  ✗ app.py error: {e}")
    traceback.print_exc()

print("\nDone.")
