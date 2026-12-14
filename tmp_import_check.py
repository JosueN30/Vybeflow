import traceback
try:
    import wsgi
    print('IMPORTED', type(wsgi.app).__name__)
except Exception as e:
    print('IMPORT_ERROR')
    traceback.print_exc()
