# -*- coding: utf-8 -*-
"""Host the clone's own waitress WSGI server through the installed native SCM service."""
from pathlib import Path
import sys, runpy
A=Path(__file__).resolve().parent
sys.path.insert(0,str(A/'_deps'))
try: import site; site.addsitedir(str(A/'_deps/Lib/site-packages'))
except ImportError: pass
sys.path.insert(0,str(A/'vendor'))
sys.stdout=open(A/'logs/service-stdout.txt','a',encoding='utf-8',buffering=1)
sys.stderr=sys.stdout
import relocatable_entry
import relocatable_server
from waitress.server import create_server
from waitress.adjustments import Adjustments

def report(status):
    try: (A/'logs'/'wsgi-lifecycle.txt').open('a').write(str(status)+'\n')
    except OSError: pass

def clone_server(listener=False):
    report('binding')
    a=Adjustments(None,host='0.0.0.0',port=7871,threads=4,url_scheme='https')
    a.listen='0.0.0.0'
    a.port=7871
    a.socket_options=[]
    s=create_server(a,relocatable_entry.app)
    report('listening '+str(s.effective_listen))
    if listener:
        report('serve-mainloop')
        s.install()
    return s

if __name__=='__main__':
    # Supervisord mode is managed by native SCM service dispatcher. Debug mode with --listener only for local isolated testing.
    if '--listener' in sys.argv:
        clone_server(True)
    else:
        s=clone_server(False)
        sys.argv=['--listen','0.0.0.0','--port','7871']
        # Pass pre-bound socket to app's main-like runner? Use native runpy private entry unchanged, this file as service adapter only.
        raise SystemExit('NotServiceMode')
