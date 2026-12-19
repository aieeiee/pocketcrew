#[cfg(not(unix))]
pub fn dedicated_agy(_logout: bool) -> Result<(), String> {
    Err("Dedicated AGY login requires a Unix SSH terminal".into())
}

#[cfg(unix)]
pub(super) fn guard(driver: &str) -> Result<Option<std::fs::File>, String> {
    use std::{env, fs, io};
    if driver != "agy" {
        return Ok(None);
    }
    let failed = "AGY dedicated login lock unavailable";
    let path = env::home_dir()
        .ok_or(failed)?
        .join(".pocketcrew/dedicated-agy.lock");
    match fs::symlink_metadata(&path) {
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(None),
        Ok(m) if m.is_file() => {}
        _ => return Err(failed.into()),
    }
    let lock = fs::File::open(path).map_err(|_| failed)?;
    fs2::FileExt::try_lock_shared(&lock).map_err(|_| "AGY login is being changed")?;
    Ok(Some(lock))
}

#[cfg(unix)]
pub fn dedicated_agy(logout: bool) -> Result<(), String> {
    use super::{Cli, Endpoint};
    use std::{
        env,
        io::{self, IsTerminal},
        process::Command,
    };

    if !io::stdin().is_terminal() || !io::stdout().is_terminal() || !io::stderr().is_terminal() {
        return Err("Dedicated AGY login requires an interactive SSH terminal".into());
    }
    let tty = env::var_os("SSH_TTY").ok_or("Use SSH with a dedicated OS login and a terminal")?;
    let endpoint = Endpoint {
        driver: "agy".into(),
        host: None,
        profile: None,
    };
    let cli = Cli::new(&endpoint, false, 600)?;
    let agy = cli.command();
    let status = Command::new("/usr/bin/python3")
        .env_clear()
        .envs(agy.get_envs().filter_map(|(k, v)| v.map(|v| (k, v))))
        .current_dir(
            agy.get_current_dir()
                .ok_or("Missing private CLI directory")?,
        )
        .args(["-I", "-S", "-c", INTERACTIVE])
        .arg(agy.get_program())
        .arg(tty)
        .arg(if logout { "logout" } else { "login" })
        .status()
        .map_err(|_| "Dedicated AGY login requires /usr/bin/python3")?;
    match status.code() {
        Some(0) => Ok(()),
        Some(20) => Err("Use SSH with a dedicated OS login and a terminal".into()),
        Some(21) => Err("AGY ownership record is busy or unavailable".into()),
        Some(22) => Err("AGY session active or cannot verify it is idle".into()),
        Some(23) => Err("AGY sign-in state is uncertain. Check it in the official CLI".into()),
        Some(24) => Err("A login already exists. Use a separate OS account".into()),
        Some(25) => Err("Cannot verify ownership of this AGY login".into()),
        Some(26) => Err("Official AGY login failed or was cancelled. Check CLI status".into()),
        Some(27) => Err("AGY logout not confirmed. Check CLI status".into()),
        _ => Err("Dedicated AGY operation incomplete. Check CLI status".into()),
    }
}

#[cfg(unix)]
const INTERACTIVE: &str = r#"
import fcntl, hashlib, os, pwd, re, resource, select, signal, stat
import subprocess as sp, sys, termios, time, urllib.parse

def require(ok, code):
    if not ok:
        raise SystemExit(code)

def ownership(home):
    root = os.path.join(home, '.pocketcrew')
    os.makedirs(root, mode=0o700, exist_ok=True)
    meta = os.lstat(root)
    require(stat.S_ISDIR(meta.st_mode) and meta.st_uid == os.getuid() and not meta.st_mode & 0o022, 21)
    path = os.path.join(root, 'dedicated-agy.lock')
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    meta = os.fstat(fd)
    require(stat.S_ISREG(meta.st_mode) and meta.st_nlink == 1 and meta.st_uid == os.getuid()
            and not meta.st_mode & 0o077 and meta.st_size <= 64, 21)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return fd

def idle():
    ps = sp.run(['/bin/ps','-U',str(os.getuid()),'-o','comm='], stdin=sp.DEVNULL,
                stdout=sp.PIPE, stderr=sp.DEVNULL, timeout=8)
    require(ps.returncode == 0 and ps.stdout.strip(), 22)
    for row in ps.stdout.lower().splitlines():
        name = os.path.basename(row.strip())
        require(name != b'agy' and not name.startswith((b'agy-',b'agy.',b'language_server_',b'antigravity'))
                and b'antigravity.app/' not in row, 22)

def identity(agy):
    r = sp.run([agy,'login','--status'], stdin=sp.DEVNULL, stdout=sp.PIPE, stderr=sp.STDOUT, timeout=15)
    text = r.stdout.strip().lower()
    if r.returncode == 1 and text.rstrip(b'.') in (b'not signed in',b'you are not signed in',
        b"error: not signed in; run 'agy login' to sign in"):
        return None
    found = re.findall(rb'(?m)^[ \t]*signed in as +<?([^@<>()\s]+@[^@<>()\s]+)>?(?=\s|$)', text)
    require(r.returncode == 0 and len(found) == 1 and len(found[0]) <= 320, 23)
    return hashlib.sha256(b'pocketcrew-identity-v1\0agy\0'+found[0]).hexdigest().encode()

def read(fd, size, deadline):
    left = deadline - time.monotonic()
    require(left > 0 and select.select([fd],[],[],left)[0], 26)
    return os.read(fd,size)

def auth_url(fd):
    deadline = time.monotonic() + 30
    data = b''
    while len(data) < 65536:
        chunk = read(fd,4096,deadline)
        require(chunk, 26)
        data += chunk
        match = re.search(rb'https://[!-~]+(?=[\s\x1b])', data)
        if match:
            url = match[0]
            u = urllib.parse.urlsplit(url)
            require(len(url) < 16384 and u.netloc in (b'accounts.google.com', b'antigravity.google')
                    and not u.fragment and not re.search(rb'[?&](?:code|access_token|client_secret|id_token)=',url.lower()), 26)
            return url
    raise SystemExit(26)

def masked_login(agy):
    settings = termios.tcgetattr(0)
    quiet = termios.tcgetattr(0)
    quiet[3] &= ~(termios.ECHO | termios.ICANON | termios.ECHONL)
    quiet[6][termios.VMIN] = 1
    quiet[6][termios.VTIME] = 0
    proc = None
    code = bytearray()
    try:
        termios.tcsetattr(0,termios.TCSAFLUSH,quiet)
        proc = sp.Popen([agy,'login','--no-browser'],stdin=sp.PIPE,stdout=sp.PIPE,
                        stderr=sp.STDOUT,start_new_session=True,bufsize=0)
        url = auth_url(proc.stdout.fileno())
        os.write(2,b'\nOpen this URL in your browser\n'+url+b'\nAuthorization code: ')
        deadline = time.monotonic()+420
        while True:
            ch = read(0,1,deadline)
            require(ch and ch not in (b'\x03',b'\x04'), 26)
            if ch in (b'\n',b'\r'):
                break
            if ch in (b'\x7f',b'\x08',b'\x15'):
                count = len(code) if ch == b'\x15' else min(1,len(code))
                if count:
                    del code[-count:]
                    os.write(2,b'\b \b'*count)
            else:
                require(33 <= ch[0] <= 126 and len(code) < 4096, 26)
                code.append(ch[0])
                os.write(2,b'*')
        os.write(2,b'\n')
        require(code, 26)
        code.append(10)
        require(proc.stdin.write(code)==len(code),26)
        code[:] = bytes(len(code))
        proc.stdin.close()
        end = time.monotonic()+90
        while read(proc.stdout.fileno(),4096,end):
            pass
        require(proc.wait(timeout=5)==0, 26)
    finally:
        code[:] = bytes(len(code))
        termios.tcsetattr(0,termios.TCSAFLUSH,settings)
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

def run(agy, tty, action, home):
    require(all(os.isatty(fd) and os.path.samefile(os.ttyname(fd),tty) for fd in (0,1,2)),20)
    require(action in ('login','logout'),20)
    try:
        fd = ownership(home)
    except OSError:
        raise SystemExit(21)
    saved = os.read(fd,65)
    idle()
    current = identity(agy)
    idle()
    if action == 'login':
        require(current is None,24)
        os.ftruncate(fd,0)
        os.fsync(fd)
        masked_login(agy)
        new = identity(agy)
        require(new,26)
        os.lseek(fd,0,os.SEEK_SET)
        require(os.write(fd,new) == 64,21)
    else:
        require(current and saved == current,25)
        r = sp.run([agy,'logout'], stdin=sp.DEVNULL, stdout=sp.DEVNULL, stderr=sp.DEVNULL, timeout=30)
        require(r.returncode == 0 and identity(agy) is None,27)
        os.ftruncate(fd,0)
    os.fsync(fd)

def cancel(*args):
    raise SystemExit(26)

if __name__ == '__main__':
    try:
        resource.setrlimit(resource.RLIMIT_CORE,(0,0))
        for sig in (signal.SIGHUP,signal.SIGTERM,signal.SIGINT,signal.SIGQUIT,signal.SIGTSTP):
            signal.signal(sig,cancel)
        home = os.environ['HOME']
        require(os.path.samefile(home,pwd.getpwuid(os.getuid()).pw_dir),20)
        run(*sys.argv[1:],home)
    except SystemExit:
        raise
    except BaseException:
        sys.exit(28)
"#;

#[cfg(all(test, unix))]
#[test]
fn dedicated_fake_pty() {
    let script = format!(
        "script={}\n{}",
        serde_json::to_string(INTERACTIVE).unwrap(),
        PTY_TEST
    );
    let status = std::process::Command::new("/usr/bin/python3")
        .args(["-I", "-S", "-c", &script])
        .stdin(std::process::Stdio::null())
        .status()
        .unwrap();
    assert!(status.success());
}

#[cfg(all(test, unix))]
const PTY_TEST: &str = r#"
import pathlib, tempfile, hashlib, pty, os, select, subprocess as sp, sys, termios, time, fcntl

fake = r'''#!/usr/bin/python3 -IS
import os,sys,pathlib
path=pathlib.Path('fixture-state')
state=path.read_text() if path.exists() else ''
args=sys.argv[1:]
if args==['login','--status']:
    if state=='unknown':
        print('Service unavailable')
        sys.exit(1)
    if not state:
        print("Error: not signed in; run 'agy login' to sign in")
        sys.exit(1)
    print('Signed in as '+state+' (personal)')
elif args==['login','--no-browser']:
    assert not state
    print('hidden-prelude',file=sys.stderr)
    if os.path.exists('untrusted'):
        print('https://invalid.example/hidden-url',flush=True)
    else:
        print('https://accounts.google.com/o/oauth2/v2/auth?client_id=example',flush=True)
    code=sys.stdin.readline().strip()
    print('hidden-echo '+code,file=sys.stderr)
    if code!='Fixture77':
        sys.exit(2)
    path.write_text('example@invalid.example')
elif args==['logout']:
    assert state
    print('hidden-logout',file=sys.stderr)
    path.unlink()
else:
    sys.exit(9)
'''

wrapped = script.split("if __name__ == '__main__':")[0]+r'''
original = sp.run
def isolated(cmd,**kw):
    if cmd[0]=='/bin/ps':
        names=b'/usr/bin/login\n'+(b'/usr/local/bin/agy\n' if os.environ['ACTIVE']=='1' else b'')
        return sp.CompletedProcess(cmd,0,stdout=names)
    assert cmd[0] == sys.argv[1] and os.path.basename(cmd[0]) == 'fake-agy'
    return original(cmd,**kw)
sp.run=isolated
run(*sys.argv[1:],os.getcwd())
'''

with tempfile.TemporaryDirectory(prefix='pocketcrew-tty-fake-') as folder:
    root=pathlib.Path(folder)
    agy=root/'fake-agy'
    agy.write_text(fake)
    agy.chmod(0o700)
    state=root/'fixture-state'
    proof=root/'.pocketcrew/dedicated-agy.lock'
    def exercise(op,expected,typed=None,active=False):
        r,w=pty.openpty()
        start=termios.tcgetattr(w)
        proc=sp.Popen(['/usr/bin/python3','-I','-S','-c',wrapped,str(agy),os.ttyname(w),op],
            cwd=folder,stdin=w,stdout=w,stderr=w,start_new_session=True,
            env={'HOME':folder,'ACTIVE':str(int(active)),'PATH':'/usr/bin:/bin'})
        output=b''
        sent=False
        try:
            stop=time.monotonic()+8
            while time.monotonic()<stop:
                if select.select([r],[],[],.05)[0]:
                    output+=os.read(r,16384)
                    if b'Authorization code: ' in output and typed is not None and not sent:
                        os.write(r,typed)
                        sent=True
                elif proc.poll() is not None:
                    break
            assert proc.wait(timeout=1)==expected,(op,expected,proc.returncode)
            assert termios.tcgetattr(w)==start,'terminal state was not restored'
            for private in [b'Fixture',b'hidden-',b'@invalid.example',b'Traceback']:
                assert private not in output,'private fixture data leaked'
            if typed is not None:
                assert sent and b'https://accounts.google.com/' in output and b'*********' in output
            else:
                assert output==b'','Unexpected output for denied operation'
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            os.close(r)
            os.close(w)

    exercise('logout',25)
    exercise('login',22,active=True)
    state.write_text('unknown')
    exercise('login',23)
    state.unlink()
    (root/'untrusted').touch()
    exercise('login',26)
    (root/'untrusted').unlink()
    exercise('login',26,b'FixtureBAD\n')
    assert not state.exists() and proof.read_bytes()==b''
    exercise('login',0,b'Fixture7A\x7f7\n')
    assert proof.read_text()==hashlib.sha256(b'pocketcrew-identity-v1\0agy\0example@invalid.example').hexdigest()
    assert proof.stat().st_mode & 0o777==0o600
    exercise('login',24)
    exercise('logout',22,active=True)
    state.write_text('other@invalid.example')
    exercise('logout',25)
    state.write_text('example@invalid.example')
    with proof.open() as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        exercise('logout',21)
    exercise('logout',0)
    assert not state.exists() and not proof.read_bytes()
    state.write_text('example@invalid.example')
    exercise('logout',25)
assert not pathlib.Path(folder).exists()
print('PASS synthetic PTY mask, redaction, restoration, ownership, wrong login, unknown state, busy, lock, logout, cleanup')
"#;
