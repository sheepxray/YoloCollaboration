# -*- coding: utf-8 -*-
import hmac, os
from app import app
TLS = os.environ.get('YOLO_COOKIE_SECURE') == '1'
app.config.update(APPLICATION_ROOT='/collaboration',
    SESSION_COOKIE_NAME='__Secure-yolo_collab_session' if TLS else 'yolo_collab_session',
    SESSION_COOKIE_SECURE=TLS, SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE='Lax',
    SESSION_COOKIE_PATH='/', PREFERRED_URL_SCHEME='https' if TLS else 'http',
    SESSION_REFRESH_EACH_REQUEST=False)
expected=os.environ['YOLO_EDGE_TOKEN']
orig=app.wsgi_app
def isolated(environ,start_response):
    auth=environ.get('HTTP_AUTHORIZATION','')
    if not hmac.compare_digest(auth,'Bearer '+expected) or environ.get('REMOTE_ADDR')!='127.0.0.1':
        start_response('403 Forbidden',[('Content-Type','text/plain'),('Content-Length','16')])
        return [b'Private worker! ']
    environ.pop('HTTP_AUTHORIZATION',None)
    environ['HTTP_X_FORWARDED_FOR']='127.0.0.1'
    environ['HTTP_X_FORWARDED_PROTO']='https'
    environ['HTTP_X_FORWARDED_HOST']='yolo11n.sadcgame.top'
    return orig(environ,start_response)
app.wsgi_app=isolated
