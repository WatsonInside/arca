"""Structural allowlist for stopped synthetic cuts only; never authorizes restart."""
import re
from pathlib import Path
SLOT='Library/Application Support/Arca'
PHASES=('started-only','settings-root-present','profile-unpublished','profile-marker-pending','profile-marker-only','selection-marker-pending')
class Refused(Exception):pass
def shape(key,phase):
    if not re.fullmatch('(donor|empty)-[a-f0-9]{32}',key) or phase not in PHASES:raise Refused
    import uuid
    stage=PHASES.index(phase);home='legacy-'+key[6:]
    app='run-'+uuid.uuid5(uuid.NAMESPACE_URL,'i01:settings:'+home).hex
    database='run-'+key[6:]
    # Positive: regular file with exact mode. Negative: private directory.
    out={'.':-0o700}
    def add(name,mode=0o600):
        for p in Path(name).parents:out[str(p)]=-0o700
        out[name]=mode
    add('started')
    if key.startswith('donor-'):
        for name in ('history.json','settings.json','instance.lock'):add(f'{key}/{SLOT}/{name}')
    if stage>=1:add(f'{app}/{SLOT}/settings.json')
    if stage>=2:
        add(database+'/synthetic.sqlite');add(home+'/'+SLOT,0o400);add(home+'/commit.seal')
        add(home+'/snapshot/instance.lock');add(home+'/snapshot/source.json',0o400)
    if stage>=3:add(home+('/ready.pending' if stage==3 else '/ready'))
    if stage==5:add(app+'/Fixtures',-0o700);add('selection.pending')
    return out

def classify(key,modes):
    for phase in PHASES:
        if shape(key,phase)==modes:return phase
    raise Refused

"""Offline preservation only. Requires stopped writers; never resumes a selection."""
from contextlib import contextmanager
import errno, hashlib, json, os, re, stat, uuid


class Hold(Exception): pass

def need(ok):
    if not ok: raise Hold('hold')

def identity(s):
    return (s.st_dev,s.st_ino,s.st_mode,s.st_uid,s.st_nlink,s.st_size,s.st_mtime_ns,s.st_ctime_ns)

def info(fd,device,directory):
    s=os.fstat(fd)
    need(s.st_uid==os.getuid()==os.geteuid()!=0 and s.st_dev==device)
    mode=stat.S_IMODE(s.st_mode)
    if directory: need(stat.S_ISDIR(s.st_mode) and mode==0o700)
    else: need(stat.S_ISREG(s.st_mode) and s.st_nlink==1 and mode in (0o400,0o600))
    return s

@contextmanager
def directory(parent,name,create=False):
    need(name not in ('','.','..') and '/' not in name)
    if create: os.mkdir(name,0o700,dir_fd=parent)
    fd=os.open(name,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=parent)
    try:
        info(fd,os.fstat(parent).st_dev,True)
        yield fd
        need(identity(os.fstat(fd))==identity(os.stat(name,dir_fd=parent,follow_symlinks=False)))
    finally: os.close(fd)

def load(parent,name,limit):
    before=os.stat(name,dir_fd=parent,follow_symlinks=False)
    need(stat.S_ISREG(before.st_mode) and 0<=before.st_size<=limit)
    fd=os.open(name,os.O_RDONLY|os.O_NONBLOCK|os.O_NOFOLLOW,dir_fd=parent)
    with os.fdopen(fd,'rb') as f:
        s=info(fd,os.fstat(parent).st_dev,False);need(identity(before)==identity(s))
        data=f.read(s.st_size+1)
        need(len(data)==s.st_size and identity(os.fstat(fd))==identity(s))
    need(identity(os.stat(name,dir_fd=parent,follow_symlinks=False))==identity(s))
    return data,s

def snapshot(root):
    modes={}; stamps={}; blobs={}; left=32*1024**2
    def walk(fd,prefix):
        nonlocal left
        s=os.fstat(fd);key=prefix.rstrip('/') or '.'
        modes[key]=-0o700;stamps[key]=identity(s)
        with os.scandir(fd) as it:
            for entry in it:
                need(len(modes)<64 and prefix.count('/')<7)
                name=entry.name;path=prefix+name
                if entry.is_dir(follow_symlinks=False):
                    with directory(fd,name) as sub: walk(sub,path+'/')
                else:
                    data,t=load(fd,name,min(left,8*1024**2));left-=len(data)
                    blobs[path]=data;stamps[path]=identity(t);modes[path]=stat.S_IMODE(t.st_mode)
        need(identity(os.fstat(fd))==identity(s))
    walk(root,'');need('started' in blobs)
    phase=classify(blobs['started'].decode('ascii'),modes)
    return phase,modes,blobs,stamps

def hashdoc(obj):
    return hashlib.sha256(json.dumps(obj,sort_keys=True,separators=(',',':')).encode()).hexdigest()

def preview(station):
    info(station,os.fstat(station).st_dev,True)
    with directory(station,'Data') as root:
        image=snapshot(root);need(image==snapshot(root))
    phase,modes,blobs,stamps=image
    content=hashdoc([phase,modes,{k:hashlib.sha256(b).hexdigest() for k,b in blobs.items()}])
    return hashdoc([content,stamps]),image

def reserve(fd,image):
    from .capacity import available
    fs=os.fstatvfs(fd);need(fs.f_frsize>0 and fs.f_bavail>=0)
    block=max(fs.f_frsize,4096)
    required=16*1024**2+block*2*len(image[1])+sum((len(b)+block-1)//block*block for b in image[2].values())
    if available(fd)<required:raise OSError(errno.ENOSPC,'reserve')

def save(fd,name,b,mode):
    out=os.open(name,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,mode,dir_fd=fd)
    with os.fdopen(out,'wb') as f:
        need(f.write(b)==len(b));f.flush();os.fsync(out)

def write_tree(fd,image,prefix=''):
    _,modes,blobs,_=image
    for path,mode in sorted(modes.items()):
        if path=='.' or not path.startswith(prefix):continue
        name=path[len(prefix):]
        if '/' in name:continue
        if mode<0:
            with directory(fd,name,True) as child:write_tree(child,image,path+'/')
        else:save(fd,name,blobs[path],mode)
    os.fsync(fd)

def receipt(name,token):return ('isolated-copy-v1 '+name+' '+token+'\n').encode('ascii')

def check(station,name,token):
    need(re.fullmatch('vault-[0-9a-f]{32}',name));actual,image=preview(station);need(actual==token)
    with directory(station,name) as dest:
        need(set(os.listdir(dest))=={'tree','receipt'})
        b,s=load(dest,'receipt',256);need(stat.S_IMODE(s.st_mode)==0o600 and b==receipt(name,token))
        with directory(dest,'tree') as tree:need(snapshot(tree)[:3]==image[:3])
    need(preview(station)[0]==token)
    return image[0]

def export(station,token,*,writers_stopped):
    need(writers_stopped is True);actual,image=preview(station);need(actual==token)
    reserve(station,image);name='vault-'+uuid.uuid4().hex
    with directory(station,name,True) as dest:
        os.fsync(station)
        with directory(dest,'tree',True) as tree:
            write_tree(tree,image);need(snapshot(tree)[:3]==image[:3])
        os.fsync(dest);need(preview(station)[0]==token)
        save(dest,'receipt',receipt(name,token),0o600);os.fsync(dest)
    check(station,name,token);return name

from contextlib import ExitStack
import fcntl
from . import first_check, layout
from .job_state import Frozen


def operate(args):
    # No arbitrary paths, promotion, repair, retry or service entry.
    need(args == ['first-inventory'] or
         (len(args)==3 and args[0]=='first-export' and args[2]=='--writers-stopped') or
         (len(args)==3 and args[0]=='first-check' and re.fullmatch('vault-[0-9a-f]{32}',args[2])))
    if len(args)>1:need(re.fullmatch('[0-9a-f]{64}',args[1]))
    phase=first_check.observe();need(phase in PHASES)
    station=layout.DATA.parent
    with ExitStack() as stack:
        fd=os.open(station,os.O_DIRECTORY|os.O_NOFOLLOW|os.O_RDONLY);stack.callback(os.close,fd)
        need(os.path.samestat(os.fstat(fd),layout.private(station)))
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        token,image=preview(fd);need(image[0]==phase)
        if len(args)>1:need(args[1]==token)
        for path in sorted(image[2]):
            if path.endswith('/instance.lock'):
                parent=stack.enter_context(directory(fd,'Data'))
                for part in path.split('/')[:-1]:parent=stack.enter_context(directory(parent,part))
                lock=os.open('instance.lock',os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=parent)
                stack.callback(os.close,lock);need(identity(os.fstat(lock))==image[3][path])
                fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        need(preview(fd)[0]==token)
        name=None
        if args[0]=='first-export':name=export(fd,token,writers_stopped=True)
        if args[0]=='first-check':
            name=args[2];need(check(fd,name,token)==phase)
        need(os.path.samestat(os.fstat(fd),layout.private(station)) and preview(fd)[0]==token)
    return dict(observed=phase,confirm=token,copy=name)


def main(args):
    try:result,code=operate(args),0
    except BlockingIOError:result,code=dict(observed='busy'),3
    except OSError as e:
        result,code=dict(observed='space' if e.errno in (errno.ENOSPC,errno.EDQUOT) else 'unverified'),5
    except (Frozen,Refused,Hold,ValueError,TypeError,KeyError,RecursionError,OverflowError,IndexError,AttributeError,first_check.sqlite3.Error):
        result,code=dict(observed='unverified'),5
    print(json.dumps(dict(schema=1,next='hold',restart=False,repair=False,**result),sort_keys=True))
    return code
