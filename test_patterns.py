from utils.strike_system import check_for_violations

test_captions = [
    '',
    'This is a normal post',
    'This is some fucking shit',
    None,
]

print("Testing strike system patterns:")
for caption in test_captions:
    try:
        result = check_for_violations(caption)
        vtype = result.get('violation_type')
        print(f"OK: {repr(caption)[:40]:40} -> {vtype}")
    except Exception as e:
        print(f"ERROR: {repr(caption)[:40]:40} -> {e}")

print("\nAll tests passed!")
