"""Transport/atomic-write utilities shared with the audited v2 prototype.
No runnable unconditional producer and no network call on import."""
from datetime import datetime
from contextlib import contextmanager
import os,signal,tempfile,urllib.request
REQUEST_TIMEOUT=12

def select_season(shortcut,now):
    regular=now.year if now.month>=7 else now.year-1
    # Audited identifiers for 2026 are season-bound; fail closed at rollover.
    if shortcut in ("uel2026","uecl2026") and regular!=2026:return None
    # PDC concluding-year competition is in December/January only.
    # Do not keep refreshing old tournament results as newly current data.
    if shortcut=="PDCDWM":
        if now.month==12:return now.year+1
        if now.month==1:return now.year
        return None
    return regular

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,req,fp,code,msg,headers,newurl):
        raise ValueError("unexpected upstream redirect")

@contextmanager
def wall_timeout(seconds):
    # Existing public GitHub workflow runs Linux, single main-thread script.
    # SIGALRM also bounds a continuously trickling response, unlike a socket
    # read timeout alone. Tests use injected local fetch functions, not HTTP.
    def expired(signum,frame):raise TimeoutError("upstream request deadline")
    old=signal.signal(signal.SIGALRM,expired)
    signal.setitimer(signal.ITIMER_REAL,seconds)
    try:yield
    finally:
        signal.setitimer(signal.ITIMER_REAL,0)
        signal.signal(signal.SIGALRM,old)

def atomic_write(path,raw):
    path.parent.mkdir(parents=True,exist_ok=True)
    fd,tmp=tempfile.mkstemp(dir=path.parent,prefix=".snapshot-v2-",suffix=".tmp")
    try:
        with os.fdopen(fd,"wb") as file:
            file.write(raw);file.flush();os.fsync(file.fileno())
        os.replace(tmp,path)
    finally:
        if os.path.exists(tmp):os.unlink(tmp)
