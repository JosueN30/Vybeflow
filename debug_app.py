"""Debug script to trace app initialization."""
import sys
sys.path.insert(0, '.')

print("1. Importing create_app...")
from app import create_app

print("2. Calling create_app()...")
app, socketio = create_app()

print(f"3. App created: {app}")
print(f"   Total routes: {len(list(app.url_map.iter_rules()))}")

# Check feature routes
feature_routes = [r for r in app.url_map.iter_rules() if 'features' in r.endpoint]
print(f"\n4. Feature routes found: {len(feature_routes)}")
for route in feature_routes[:5]:
    print(f"   - {route.rule} ({route.endpoint})")

# Test with test client
print("\n5. Testing with Flask test client...")
with app.test_client() as client:
    response = client.get('/api/features/status')
    print(f"   GET /api/features/status: {response.status_code}")
    if response.status_code == 200:
        print(f"   ✓ Works with test client!")
    else:
        print(f"   ✗ Failed: {response.json}")

# Check if we can access routes directly
print("\n6. Testing direct route match...")
with app.test_request_context('/api/features/status'):
    try:
        from flask import url_for
        # This should work if the route exists
        print(f"   route_for('features.get_features_status'): {url_for('features.get_features_status')}")
    except Exception as e:
        print(f"   Error: {e}")

# Now run a small test server
print("\n7. Starting test server on port 5001...")
app.run(host='127.0.0.1', port=5001, debug=False, use_reloader=False, threaded=True)
