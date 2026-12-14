#!/usr/bin/env python3
"""Minimal Flask app with simple test route"""
import sys
sys.path.insert(0, '.')

from flask import Flask, jsonify

# Create minimal app
app = Flask(__name__)
app.secret_key = 'test_secret_key'

# Simple test route
@app.route('/api/test', methods=['GET'])
def test_route():
    return jsonify({'status': 'ok', 'message': 'Test route works'})

# Another test route
@app.route('/simple', methods=['GET'])
def simple_route():
    return 'Simple works'

# Now register features blueprint
from routes.critical_features import features_bp
app.register_blueprint(features_bp)

# List routes
print("Routes with 'test', 'simple', or 'features':")
for rule in app.url_map.iter_rules():
    if any(word in str(rule) for word in ['test', 'simple', 'features', 'e2e']):
        print(f"  {rule}")

if __name__ == '__main__':
    import sys
    import urllib.request
    
    print(f"\nStarting Flask app on http://127.0.0.1:5000...")
    
    # Run in a thread so we can test immediately
    import threading
    thread = threading.Thread(target=lambda: app.run(host='127.0.0.1', port=5000, debug=False, use_reloader=False, threaded=True), daemon=True)
    thread.start()
    
    # Wait a moment for server to start
    import time
    time.sleep(2)
    
    # Test endpoints
    print("\nTesting endpoints:")
    for url in ['/api/test', '/simple', '/api/features/status', '/api/e2e/groups']:
        try:
            response = urllib.request.urlopen(f'http://127.0.0.1:5000{url}', timeout=2)
            print(f"  {url}: {response.status} - {response.read().decode()[:100]}")
        except Exception as e:
            print(f"  {url}: ERROR - {e}")
    
    # Keep the main thread alive
    thread.join()
