#!/usr/bin/env python3
"""Test server that logs all requests"""
import sys
sys.path.insert(0, '.')

from app import app

# Add before_request handler to log all requests
@app.before_request
def log_request():
    from flask import request
    print(f"\nDEBUG: Incoming request: {request.method} {request.path}")

# Add after_request handler to log responses
@app.after_request
def log_response(response):
    from flask import request
    print(f"DEBUG: Response: {response.status_code} for {request.method} {request.path}")
    return response

# List all routes on startup
print("Routes registered at startup:")
feature_routes = [r for r in app.url_map.iter_rules() if 'features' in r.endpoint]
print(f"  Feature routes: {len(feature_routes)}")
for route in feature_routes[:5]:
    print(f"    - {route}")

# Run server
if __name__ == '__main__':
    print('\nStarting server on http://127.0.0.1:5000')
    app.run(host='127.0.0.1', port=5000, debug=False, use_reloader=False, threaded=True)
