"""Debug WSGI wrapper to trace requests"""
import sys
sys.path.insert(0, '.')

from wsgi import app as flask_app

# Wrap the Flask app with debug middleware
def debug_wsgi_app(environ, start_response):
    path = environ.get('PATH_INFO', '')
    method = environ.get('REQUEST_METHOD', '')
    
    with open('vybeflow_debug.log', 'a') as f:
        f.write(f"\n[DEBUG-WSGI] Incoming request: {method} {path}\n")
        f.write(f"[DEBUG-WSGI] Content-Type: {environ.get('CONTENT_TYPE', 'None')}\n")
        f.flush()
    
    # Call the Flask app
    try:
        result = flask_app(environ, start_response)
        with open('vybeflow_debug.log', 'a') as f:
            f.write(f"[DEBUG-WSGI] Response sent\n")
            f.flush()
        return result
    except Exception as e:
        with open('vybeflow_debug.log', 'a') as f:
            f.write(f"[DEBUG-WSGI] Exception: {e}\n")
            f.flush()
        raise

if __name__ == '__main__':
    import waitress
    with open('vybeflow_debug.log', 'w') as f:
        f.write("Starting debug WSGI server...\n")
    waitress.serve(debug_wsgi_app, host='127.0.0.1', port=5000)
