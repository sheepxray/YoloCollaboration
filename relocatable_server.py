# -*- coding: utf-8 -*-
"""Local LAN HTTP app with the original /collaboration route and isolated storage."""
from pathlib import Path
import argparse, os, sys

HERE=Path(__file__).resolve().parent
PREFIX='/collaboration'
app=None

def collaboration(environ, start_response):
    # Remount with the exact same URL prefix used in the original deployment.
    path=environ.get('PATH_INFO','')
    if path != PREFIX and not path.startswith(PREFIX+'/'):
        start_response('404 Not Found',[('Content-Type','text/plain; charset=utf-8')])
        return [b'Not Found']
    original_path=path[len(PREFIX):] or '/'
    original_script=environ.get('SCRIPT_NAME','')
    changed={'PATH_INFO':original_path,'SCRIPT_NAME':original_script+PREFIX}
    saved={k:environ.get(k) for k in changed}
    environ.update(changed)
    try:
        response=app(environ,start_response)
        def finish():
            try: yield from response
            finally:
                if hasattr(response,'close'): response.close()
                for k,v in saved.items():
                    if v is None: environ.pop(k,None)
                    else: environ[k]=v
        return finish()
    except BaseException:
        for k,v in saved.items():
            if v is None: environ.pop(k,None)
            else: environ[k]=v
        raise

def main():
    global app
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--listen',default='0.0.0.0')
    parser.add_argument('--port',type=int,default=7871)
    args=parser.parse_args()
    if args.listen not in ('127.0.0.1','0.0.0.0'):
        parser.error('target address must be loopback or all LAN interfaces')
    if not 1024<=args.port<=65535:
        parser.error('choose a non-privileged local port')
    os.environ['PYTHONUTF8']='1'
    os.environ.pop('YOLO_COOKIE_SECURE',None)
    sys.path.insert(0,str(HERE/'_deps'))
    from relocatable_entry import app as original_app
    app=original_app
    from waitress import serve
    print('YOLO listening on http://%s:%d/collaboration/' % (args.listen,args.port),flush=True)
    serve(collaboration,host=args.listen,port=args.port,threads=4,url_scheme='https')

if __name__=='__main__':
    main()
