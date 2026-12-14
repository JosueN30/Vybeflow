#!/usr/bin/env python3
"""Debug routing issue"""
import sys
sys.path.insert(0, '.')

from wsgi import app

print("=== Checking routes ===\n")

# Get all routes and their details
print("Posts routes:")
for rule in app.url_map.iter_rules():
    if 'posts' in rule.rule:
        print(f"  {rule.rule}")
        print(f"    endpoint: {rule.endpoint}")
        print(f"    methods: {rule.methods}")
        print(f"    blueprint: {rule.blueprint if hasattr(rule, 'blueprint') else 'N/A'}")
        print()

print("Features routes:")
for rule in app.url_map.iter_rules():
    if 'features' in rule.rule or '/api/e2e' in rule.rule:
        print(f"  {rule.rule}")
        print(f"    endpoint: {rule.endpoint}")
        print(f"    methods: {rule.methods}")
        print(f"    blueprint: {rule.blueprint if hasattr(rule, 'blueprint') else 'N/A'}")
        break

# Try to match a URL
print("\n=== URL Matching ===\n")
with app.test_request_context():
    from flask import url_for
    try:
        print(f"url_for('posts_api.posts_list'): {url_for('posts_api.posts_list')}")
    except Exception as e:
        print(f"Error: {e}")
    
    try:
        print(f"url_for('features.get_features_status'): {url_for('features.get_features_status')}")
    except Exception as e:
        print(f"Error: {e}")

# Test with matcher
print("\n=== Testing with matcher ===\n")
adapter = app.url_map.bind('127.0.0.1')
try:
    endpoint, values = adapter.match('/api/posts', method='GET')
    print(f"GET /api/posts -> endpoint={endpoint}, values={values}")
except Exception as e:
    print(f"GET /api/posts: {e}")

try:
    endpoint, values = adapter.match('/api/features/status', method='GET')
    print(f"GET /api/features/status -> endpoint={endpoint}, values={values}")
except Exception as e:
    print(f"GET /api/features/status: {e}")
