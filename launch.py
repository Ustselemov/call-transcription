"""Forward WSL diagnostics except the specific localhost NAT notice."""
import os
import subprocess
import sys
import time
from pathlib import Path

def diagnostic(raw):
    if b'\0' in raw:
        raw=raw.lstrip(b'\0')
        if b'\0' in raw:
            raw=(raw+b'\0'*(len(raw)%2)).decode('utf-16le','replace').encode()
    line=raw.decode('utf8','replace')
    lower=line.lower().strip()
    notice=(lower.startswith('wsl:') and all(x in lower for x in ('localhost','nat'))
            and ('not mirrored' in lower or 'не отраж' in lower or 'не зеркал' in lower)
            and ('proxy' in lower or 'прокси' in lower))
    return line,notice

def keep_alive():
    # No console, inherited output pipe or extra login-time service.
    heartbeat = Path('state/keep-alive.log')
    before = heartbeat.stat().st_mtime_ns if heartbeat.exists() else None
    client = subprocess.Popen(
        ['wsl.exe','-d','Ubuntu-24.04','-u','root','--cd',os.getcwd(),
         '--exec','bash','keep-alive.sh'],
        stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP)
    for _ in range(120):
        rc=client.poll()
        if rc is not None:
            return rc==0  # Lock already held by an earlier client.
        if heartbeat.exists() and heartbeat.stat().st_mtime_ns!=before:
            return True
        time.sleep(.25)
    return False

def preflight():
    env_file = Path(".env")
    if not os.getenv("CALLREC_TELEGRAM_TOKEN") and not (
        env_file.is_file() and any(
            key.strip() == "CALLREC_TELEGRAM_TOKEN" and value.strip().strip(chr(34)+chr(39))
            for key, _, value in (line.partition("=") for line in
                                  env_file.read_text("utf-8-sig").splitlines()))):
        print("Set CALLREC_TELEGRAM_TOKEN in the local .env file. Keep existing settings.")
        return False
    try:
        result = subprocess.run(["wsl.exe", "-l", "-q"], capture_output=True,
                                env=dict(os.environ, WSL_UTF8="1"))
    except FileNotFoundError:
        print("Windows Subsystem for Linux is required.")
        return False
    names = result.stdout.replace(b"\0", b"").decode("utf8", "replace").splitlines()
    if "Ubuntu-24.04" not in names:
        print("Ubuntu-24.04 is unavailable. Run under the Windows account that owns the WSL Docker installation.")
        return False
    return True

def main():
    script=sys.argv[1]
    if script not in ('start.sh','verify.sh','live-check.sh','accept-txt.sh','gpu-check.sh'):
        return 2
    if script == 'start.sh' and not preflight():
        return 1
    Path('state').mkdir(exist_ok=True)
    if script == 'accept-txt.sh' and Path('state/quick-check').exists():
        script = 'checks/quick.sh'
    elif script == 'accept-txt.sh' and Path('state/ready-check').exists():
        script = 'checks/ready.sh'
    with subprocess.Popen(['wsl.exe','-d','Ubuntu-24.04','-u','root','--cd',os.getcwd(),
                           '--exec','bash',script],stderr=subprocess.PIPE,
                          env=dict(os.environ,WSL_UTF8='1')) as p:
        for raw in p.stderr:
            line,notice=diagnostic(raw)
            if notice:
                Path('state/wsl-notice.log').write_text(line,encoding='utf8')
            else:
                print(line,end='',file=sys.stderr,flush=True)
        rc=p.wait()
    if (rc==0 and script!='live-check.sh') or (rc!=0 and script=='checks/ready.sh'):
        if not keep_alive():
            print('Фоновая работа Ubuntu не подтверждена. Повторите Запустить-Docker.bat.')
            return rc or 1
        if rc==0:
            print('Бот работает в фоне. Окно можно закрыть.')
        else:
            print('Ubuntu оставлена в фоне. Проверка бота не завершена.')
    return rc

if __name__=='__main__':
    sys.exit(main())
