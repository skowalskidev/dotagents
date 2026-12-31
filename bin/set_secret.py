#!/usr/bin/env python3
"""Save prefixed tokens in an env file, here or on another machine of ours, without echoing a value.

mainstream: getpass + atomic_file, Python standard library,
https://docs.python.org/3/library/getpass.html
GitHub CLI uses an interactive secret prompt: https://cli.github.com/manual/gh_secret_set

Usage: python3 /absolute/path/to/set_secret.py [--on machine] /absolute/secret.env KEY prefix [KEY2 prefix2 ...]
       python3 ~/.agents/bin/set_secret.py --missing    every key this project's routes name and this machine lacks, in one sitting
The file is absolute or starts with ~/. A value is accepted only at the hidden terminal prompt, never as an argument or clipboard read.
--on starts this same program there in a terminal of its own, so the value is typed into that machine and touches no file and no argument here.
"""
import argparse
import fcntl
import getpass
import os
import re
import shlex
import stat
import subprocess
import sys
import warnings
from pathlib import Path

import atomic_file


class Invalid(Exception):
    pass


class Arguments(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, 'Invalid arguments; use --help. Never pass the value as an argument.\n')


def target_path(text):
    path=Path(text).expanduser()
    if path.is_relative_to(Path.home()/'.config'):
        path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    if not path.is_absolute() or not path.parent.is_dir():
        raise Invalid('Use an absolute target file in an existing directory.')
    path=path.parent.resolve()/path.name
    if path.is_symlink() or path.exists() and not path.is_file():
        raise Invalid('Use the actual secret file, not a symlink or special file.')
    config=Path.home()/'.agents'
    if path.is_relative_to(config.resolve()):
        raise Invalid('Secrets belong outside the config repository.')
    env=dict(os.environ,LC_ALL='C')
    repo=subprocess.run(['git','-C',str(path.parent),'rev-parse','--show-toplevel'],capture_output=True,text=True,env=env,timeout=5)
    if repo.returncode==0:
        root=repo.stdout.strip()
        own,shared=subprocess.run(['git','-C',root,'rev-parse','--path-format=absolute','--git-dir','--git-common-dir'],
                                  capture_output=True,text=True,env=env,timeout=5).stdout.split('\n')[:2]
        if own!=shared:  # 29 Dec 2026: his test key stood in one and went with it, and he had to make another
            raise Invalid('A worktree ends with its work, and the key with it. Save it as ~/.config/<project>/<name>.env.')
        tracked=subprocess.run(['git','--literal-pathspecs','-C',root,'ls-files','--error-unmatch','--',str(path)],capture_output=True,env=env,timeout=5)
        ignored=subprocess.run(['git','-C',root,'check-ignore','-q','--',str(path)],capture_output=True,env=env,timeout=5)
        if tracked.returncode != 1 or ignored.returncode != 0:
            raise Invalid('Use a secret home outside repositories or an already ignored local env file.')
    elif repo.returncode!=128 or not repo.stderr.startswith('fatal: not a git repository'):
        raise Invalid('Could not verify the target repository boundary.')
    return path


def read_secret(key='value'):
    with warnings.catch_warnings():
        warnings.simplefilter('error',getpass.GetPassWarning)
        return getpass.getpass(f'Paste {key} (hidden): ')


def once(value,prefix):
    """The value itself when it was pasted two or three times over: 328 characters stood where 164 belong (31 Dec 2026)."""
    parts=[value[:len(value)//n] for n in (2,3) if value and value==value[:len(value)//n]*n]
    return next((part for part in parts if part.startswith(prefix) and len(part)>len(prefix)),value)


def take(path,key,prefix):
    """Ask for one value until it fits, and save it; a key that a route names gets its end too."""
    for last in (False,False,True):  # a wrong paste costs one more paste, not another run
        value=read_secret(key)
        one=once(value,prefix)
        try:
            save(path,key,prefix,one)
            break
        except Invalid as error:
            if last or not value:
                raise
            print(f'{error} {key} starts with {prefix}',file=sys.stderr)
    print(f'saved {key} ({len(one)} chars)'+(', once: it was pasted more than once' if one!=value else ''))


def note_ends(path,keys):
    """Ask once when the new keys end, for the daily look that asks for the next one a week ahead (login_ends.py)."""
    import connector_registry as registry
    try:
        routes=[row for row in registry.local_keys() if row['path'].resolve()==path and set(row['var'])&set(keys)]
        if not routes:
            return
        said=input('It ends on (YYYY-MM-DD, empty when it never does): ').strip()
        stamp=registry.now_utc().replace(microsecond=0)
        ends=registry.expiry_stamp(stamp,said)
        for row in routes:
            registry.write_note(row['root'],row['name'],'ok',{'at':stamp.isoformat().replace('+00:00','Z'),'by':'human','project':'','note':'new key saved',
                                                             **({'expiresAt':ends} if ends else {})},new_key=True)
    except (OSError,registry.RegistryError) as why:
        print(f'The key is saved; its end is not on record ({type(why).__name__}).',file=sys.stderr)


def missing():
    """One sitting: every key of this folder's routes that this machine lacks. One without a known start is named with its steps."""
    import connector_registry as registry
    lacks=[row for row in registry.local_keys(Path.cwd()) if not row['here']]
    asked=set()
    for row in lacks:
        if len(row['prefix'])!=len(row['var']) or not row['var']:
            print(f"{row['name']}: "+' '.join(row['steps']))
            continue
        path=target_path(str(row['path']))
        new=[(key,start) for key,start in zip(row['var'],row['prefix']) if (path,key) not in asked]
        for key,start in new:
            print(f"{row['name']}: "+' '.join(row['steps'][:1]))
            take(path,key,start)
            asked.add((path,key))
        if new:
            note_ends(path,[key for key,_ in new])
    print(f'{len(asked)} saved' if lacks else 'Nothing is missing here.')


def save(path,key,prefix,value):
    # Prefixed API tokens are single-line literals, safe in both dotenv parsers and sourced shells.
    if not value.startswith(prefix) or len(value)<=len(prefix) or not re.fullmatch(r'[A-Za-z0-9._~+/:=@%,-]+',value):
        raise Invalid('Not saved: the value must be a single-line token with the expected prefix.')
    lock=path.with_name(path.name+'.lock')
    fd=os.open(str(lock),os.O_CREAT|os.O_RDWR|getattr(os,'O_NOFOLLOW',0),0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise Invalid('Not saved: invalid target lock.')
        os.fchmod(fd,0o600)
        fcntl.flock(fd,fcntl.LOCK_EX)
        # Validate again under the lock, before reading any existing credential material.
        target_path(str(path))
        original=path.read_bytes().decode('utf-8') if path.exists() else ''
        ending='\r\n' if '\r\n' in original else '\n'
        pattern=re.compile(r'^(\s*(?:export\s+)?)'+re.escape(key)+r'\s*=')
        lines=[];found=False
        for line in original.splitlines(keepends=True):
            match=pattern.match(line)
            if match:
                if not found:
                    lines.append(match[1]+key+'='+value+ending)
                    found=True
            else:
                lines.append(line)
        if not found:
            if lines and not lines[-1].endswith(('\n','\r')):
                lines[-1]+=ending
            lines.append(key+'='+value+ending)
        atomic_file.write_text(path,''.join(lines),mode=0o600,encoding='utf-8')
    finally:
        os.close(fd)


def there(machine,words):
    """This program on MACHINE, by the register's own route to it: a terminal there (-tt) keeps the prompt hidden."""
    import machine_allocator
    if not sys.stdin.isatty():
        raise Invalid('A person types the value, in a terminal.')
    try:
        route=machine_allocator.ssh_argv(machine,timeout=10)
    except ValueError as why:
        raise Invalid(f'{machine}: {why}')
    code=subprocess.run([*route[:-1],'-tt',route[-1],'python3 ~/.agents/bin/set_secret.py '+shlex.join(words)]).returncode
    if code==255:
        raise Invalid(f'Not saved: {machine} does not answer.')
    return code


def main(argv=None):
    ap=Arguments(description=__doc__.splitlines()[0])
    ap.add_argument('--on',help='a machine of the register; the value is typed into it')
    ap.add_argument('--missing',action='store_true',help="every key this project's routes name and this machine lacks")
    ap.add_argument('file',nargs='?',help='absolute existing secret home or ignored local env file, or one that starts with ~/')
    ap.add_argument('pairs',nargs='*',metavar='KEY prefix',help='environment variable name and expected public prefix, never the secret value')
    args=ap.parse_args(argv)
    pairs=list(zip(args.pairs[::2],args.pairs[1::2]))
    try:
        if bool(args.file and args.pairs)==args.missing or args.missing and args.on or len(args.pairs)%2 or any(not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*',key) or not re.fullmatch(r'[A-Za-z0-9._-]{1,24}',prefix) for key,prefix in pairs):
            raise Invalid('Use a valid variable name and a nonempty public prefix for each value.')
        if args.on:
            home=str(Path.home())+'/'  # his shell already wrote ~/ out as this machine's home
            return there(args.on,['~/'+args.file.removeprefix(home) if args.file.startswith(home) else args.file,*args.pairs])
        if args.missing:
            missing()
            return 0
        path=target_path(args.file)
        for key,prefix in pairs:
            take(path,key,prefix)
        note_ends(path,[key for key,_ in pairs])
        return 0
    except Invalid as error:
        print(str(error),file=sys.stderr)
    except (KeyboardInterrupt,EOFError):
        print('Not saved.',file=sys.stderr)
    except Exception:
        # Exception text can contain an old or new value (e.g. a codec error); never print it.
        print('Not saved: hidden input or the target file is unavailable.',file=sys.stderr)
    return 1


if __name__=='__main__':
    raise SystemExit(main())
