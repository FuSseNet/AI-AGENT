"""Native tool schemas; filesystem execution is delegated to fixed container code."""

from __future__ import annotations

import json
import re

from .sandbox import DockerSandbox, SandboxError, safe_relative


# This is application code, not a script loaded from the project or a skill.
# It is passed as one literal argv item to isolated Python in the container.
WORKER = r'''
import codecs, difflib, hashlib, json, os, re, stat
from pathlib import Path, PureWindowsPath

ROOT = Path('/work')
SKIP = {'.git','.hg','.svn','.venv','venv','env','node_modules','vendor','packages',
        'build','dist','target','bin','obj','out','__pycache__','.cache','.gradle',
        '.next','.nuxt','.pytest_cache','.mypy_cache','.ruff_cache','coverage',
        'secrets','credentials','keys','certs','certificates','private_keys','keystore'}
HIDDEN_DIRS = {'.github','.gitlab'}
HIDDEN_FILES = {'.gitignore','.gitattributes','.editorconfig','.dockerignore','.prettierrc','.eslintrc'}
KEY_SUFFIXES = {'.pem','.key','.p12','.pfx','.crt','.cer','.der','.jks','.keystore','.kdbx','.gpg','.pgp','.pub'}
DATA_SUFFIXES = {'','.json','.json5','.yaml','.yml','.toml','.ini','.cfg','.conf','.properties','.xml',
                 '.txt','.md','.rst','.text','.csv','.tsv','.config','.env','.log','.bak','.backup','.old'}
WORDS = {'credential','credentials','secret','secrets','password','passwords','token','tokens',
         'keystore','keystores','certificate','certificates','cert','certs','key','keys','apikey','apikeys',
         'privatekey','privatekeys'}
RESERVED = {'con','prn','aux','nul'} | {f'{p}{i}' for p in ('com','lpt') for i in range(1,10)}

def fail(message):
    raise ValueError(message)

def hidden(name, directory):
    return name.lower() in (HIDDEN_DIRS if directory else HIDDEN_FILES) or (
        not directory and any(name.lower().startswith(p) and name.lower()[len(p):] in
        {'.json','.json5','.yaml','.yml','.toml','.js','.cjs','.mjs'} for p in ('.prettierrc','.eslintrc')))

def secret(name):
    lowered = name.lower()
    suffixes = Path(lowered).suffixes
    if lowered == '.env' or lowered.startswith('.env.') or '.env' in suffixes:
        return True
    if any(s in KEY_SUFFIXES for s in suffixes):
        return True
    if any(lowered == key or any(lowered.startswith(key+c) for c in '._-') for key in
           ('id_rsa','id_dsa','id_ecdsa','id_ed25519','authorized_keys','known_hosts')):
        return True
    suffix = Path(lowered).suffix
    stem = lowered[:-len(suffix)] if suffix else lowered
    return suffix in DATA_SUFFIXES and (bool(set(re.split(r'[._\-\s]+',stem)) & WORDS) or bool(
        re.search(r'(?:^|_)(?:private_keys?|privatekeys?|api_keys?|apikeys?|service_account|serviceaccount)(?:_|$)',
                  re.sub(r'[.\-\s]+','_',stem))))

def safe(value, directory=False, root=ROOT):
    if value == '.' and directory:
        return ROOT
    if not isinstance(value,str) or not value or len(value)>1024 or PureWindowsPath(value).drive or PureWindowsPath(value).root:
        fail('Relative path required')
    parts = value.split('/')
    for i, part in enumerate(parts):
        is_dir = i < len(parts)-1 or directory
        if (not part or part in {'.','..'} or part[-1] in '. ' or any(ord(c)<32 or c in '/\\:~' for c in part)
            or part.split('.')[0].lower() in RESERVED or part.lower() in SKIP
            or part.startswith('.') and not hidden(part,is_dir) or not is_dir and secret(part)):
            fail('Path excluded')
    path = root.joinpath(*parts)
    for parent in [*reversed(path.parents),path]:
        if parent == root or root in parent.parents:
            if parent.exists() or parent.is_symlink():
                info=parent.lstat()
                if stat.S_ISLNK(info.st_mode) or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                    fail('Links and special files forbidden')
                if stat.S_ISREG(info.st_mode) and info.st_nlink!=1:
                    fail('Hardlinks forbidden')
    return path

def read(path):
    before=path.lstat()
    if not stat.S_ISREG(before.st_mode) or before.st_nlink!=1 or before.st_size>2*1024*1024:
        fail('Expected ordinary file up to 2 MiB')
    with os.fdopen(os.open(path,os.O_RDONLY|os.O_NOFOLLOW),'rb') as f:
        info=os.fstat(f.fileno())
        if info.st_nlink!=1 or (info.st_ino,info.st_dev)!=(before.st_ino,before.st_dev):
            fail('File changed')
        data=f.read(2*1024*1024+1)
    if len(data)>2*1024*1024:
        fail('File too large')
    return data

def text(data):
    enc='utf-32' if data.startswith((codecs.BOM_UTF32_LE,codecs.BOM_UTF32_BE)) else (
        'utf-16' if data.startswith((codecs.BOM_UTF16_LE,codecs.BOM_UTF16_BE)) else 'utf-8-sig')
    s=data.decode(enc)
    if any(ord(c)<32 and c not in '\t\n\r\f' for c in s):
        fail('Binary content is not model-readable text')
    return s

def hashed(data):
    return hashlib.sha256(data).hexdigest()

def expected(path, expected_hash):
    if expected_hash=='missing':
        if path.exists() or path.is_symlink():
            fail('Conflict: file already exists')
        return b''
    if not isinstance(expected_hash,str) or not re.fullmatch('[0-9a-f]{64}',expected_hash):
        fail('Expected SHA-256 required')
    old=read(path)
    if hashed(old)!=expected_hash:
        fail('Conflict: file changed')
    return old

def store(path, body):
    if len(body)>65536:
        fail('Write limited to 64 KiB')
    path.parent.mkdir(parents=True,exist_ok=True)
    safe(path.relative_to(ROOT).as_posix())
    temporary=path.with_name('assistant-write-'+os.urandom(16).hex()+'.tmp')
    try:
        fd=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o666)
        with os.fdopen(fd,'wb') as f:
            f.write(body)
        os.chmod(temporary,0o666)
        os.replace(temporary,path)
    finally:
        if temporary.exists(): temporary.unlink()

def run(request):
    operation=request['operation']; args=request['arguments']; mode=request['mode']
    if not isinstance(args,dict) or mode not in {'read','edit'}:
        fail('Invalid request')
    if operation=='list_directory':
        if set(args)-{'path','depth','limit'}: fail('Unknown arguments')
        path=safe(args.get('path','.'),True); depth=args.get('depth',1); limit=args.get('limit',100)
        if type(depth)!=int or not 1<=depth<=4 or type(limit)!=int or not 1<=limit<=200:
            fail('Invalid listing limits')
        entries=[]; scanned=0; truncated=False; pending=[(path,0)]
        while pending:
            directory,level=pending.pop()
            safe(directory.relative_to(ROOT).as_posix() if directory!=ROOT else '.',True)
            with os.scandir(directory) as iterator:
                batch=[]
                for e in iterator:
                    scanned+=1
                    if scanned>4000:
                        truncated=True; break
                    batch.append(e)
            for entry in sorted(batch,key=lambda e:e.name):
                p=Path(entry.path); isdir=p.is_dir(); rel=p.relative_to(ROOT).as_posix()
                try: safe(rel,isdir)
                except ValueError: continue
                if len(entries)>=limit:
                    truncated=True; break
                info=p.lstat()
                entries.append({'path':rel,'type':'directory' if isdir else 'file','bytes':None if isdir else info.st_size})
                if isdir and level+1<depth: pending.append((p,level+1))
            if truncated: break
        return {'ok':True,'entries':entries,'truncated':truncated,'scanned':scanned}
    if operation=='read_file':
        if set(args)-{'path','start_line','max_lines','max_bytes'} or 'path' not in args: fail('Invalid read arguments')
        value=args['path']
        path=safe(value[8:],root=Path('/inputs')) if value.startswith('/inputs/') else safe(value)
        start=args.get('start_line',1); maximum=args.get('max_lines',200)
        budget=args.get('max_bytes',16384)
        if (type(start)!=int or start<1 or type(maximum)!=int or not 1<=maximum<=500
            or type(budget)!=int or not 1<=budget<=16384): fail('Invalid fragment bounds')
        data=read(path); content=text(data); lines=content.splitlines(keepends=True)
        if start>len(lines)+1: fail('Start line outside file')
        result=[]; size=0
        for line in lines[start-1:start-1+maximum]:
            count=len(line.encode('utf-8'))
            if size+count>budget: break
            size+=count; result.append(line)
        if not result and start<=len(lines): fail('Line exceeds remaining read budget')
        end=start+len(result)-1 if result else 0
        return {'ok':True,'path':args['path'],'content':''.join(result),'sha256':hashed(data),
                'start_line':start,'end_line':end,'total_lines':len(lines),'bytes':size,
                'next_line':end+1 if end and end<len(lines) else None}
    if operation in {'write_file','patch_file'}:
        if mode!='edit': fail('Read profile forbids writes')
        required={'path','expected_sha256','content'} if operation=='write_file' else {'path','expected_sha256','old_text','new_text'}
        if set(args)!=required: fail('Invalid write arguments')
        path=safe(args['path']); old=expected(path,args['expected_sha256'])
        if operation=='write_file':
            if not isinstance(args['content'],str): fail('Text content required')
            body=args['content'].encode('utf-8')
        else:
            if args['expected_sha256']=='missing': fail('Patch requires existing file hash')
            old_text=args['old_text']; new_text=args['new_text']
            if not isinstance(old_text,str) or not old_text or not isinstance(new_text,str): fail('Invalid replacement')
            original=text(old)
            if original.count(old_text)!=1: fail('Old text must match exactly once')
            body=original.replace(old_text,new_text,1).encode('utf-8')
        store(path,body)
        try:
            diff=''.join(difflib.unified_diff(text(old).splitlines(True),text(body).splitlines(True),
                        fromfile=args['path'],tofile=args['path']))[:16384]
        except (ValueError,UnicodeError): diff='Binary replaced with UTF-8 text'
        return {'ok':True,'path':args['path'],'sha256':hashed(body),'bytes':len(body),'diff':diff}
    fail('Unknown operation')

try:
    raw=__import__('sys').stdin.buffer.read(131073)
    if len(raw)>131072: fail('Request too large')
    response=run(json.loads(raw))
except (ValueError,TypeError,KeyError,OSError,UnicodeError,RecursionError):
    response={'ok':False,'error':'Invalid path, content, conflict, permissions or operation bounds'}
print(json.dumps(response,ensure_ascii=False,allow_nan=False))
'''


def _definition(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {"type": "function", "function": {"name": name, "description": description,
            "parameters": {"type": "object", "properties": properties,
                           "required": required, "additionalProperties": False}}}


class SandboxToolSet:
    """Compatible with AgentRunner; permission profile is controller-owned."""
    def __init__(self, backend: DockerSandbox, *, read_budget: int = 16384):
        if type(read_budget) is not int or not 1 <= read_budget <= 1048576:
            raise SandboxError("Неверный бюджет чтения.")
        self.backend = backend
        self.remaining_read_bytes = read_budget
        snapshot = backend.manager.load(backend.task_id)
        self.mode, self.git = snapshot.mode, snapshot.git

    @property
    def definitions(self) -> list[dict]:
        path = {"type": "string", "description": "Относительный путь внутри /work; исходник вне контейнера недоступен."}
        digest = {"type": "string", "description": "SHA-256 из read_file; для нового write_file ровно missing."}
        definitions = [
            _definition("list_directory", "Иерархический список разрешённой рабочей копии внутри sandbox.",
                        {"path": {"type": "string"}, "depth": {"type": "integer", "minimum": 1, "maximum": 4},
                         "limit": {"type": "integer", "minimum": 1, "maximum": 200}}, []),
            _definition("read_file", "Читать фрагмент текста и SHA-256 в контейнере; бинарные ресурсы не декодируются.",
                        {"path": path, "start_line": {"type": "integer", "minimum": 1},
                         "max_lines": {"type": "integer", "minimum": 1, "maximum": 500}}, ["path"]),
            _definition("run_shell", "Запустить Bash или PowerShell 7 внутри изолированного Linux-контейнера. "
                        "Нет сети, ключей, исходного проекта и Docker socket. Результат ограничен по времени и выводу.",
                        {"command": {"type": "string"}, "shell": {"type": "string", "enum": ["bash", "pwsh"]}},
                        ["command"])]
        if self.mode == "edit":
            definitions.extend([
                _definition("write_file", "Создать или заменить UTF-8 файл рабочей копии; исходник не меняется. "
                            "Обязателен ожидаемый hash или missing для нового файла.",
                            {"path": path, "expected_sha256": digest, "content": {"type": "string"}},
                            ["path", "expected_sha256", "content"]),
                _definition("patch_file", "Заменить ровно одно совпадение в рабочей копии после проверки SHA-256.",
                            {"path": path, "expected_sha256": digest, "old_text": {"type": "string"},
                             "new_text": {"type": "string"}},
                            ["path", "expected_sha256", "old_text", "new_text"])])
        if self.git:
            definitions.extend([
                _definition("git_status", "Состояние рабочей копии и индекса снимка.", {}, []),
                _definition("git_diff", "Изменения рабочей копии или индекса снимка.",
                            {"staged": {"type": "boolean"}, "path": path}, []),
                _definition("git_log", "Последние коммиты текущей ветки снимка.", {}, []),
                _definition("git_show", "Показать коммит снимка по хешу, по умолчанию HEAD.",
                            {"commit": {"type": "string"}}, [])])
            if self.mode == "edit":
                definitions.extend([
                    _definition("git_stage", "Добавить путь в индекс снимка.", {"path": path}, ["path"]),
                    _definition("git_commit", "Создать коммит из индекса снимка.",
                                {"message": {"type": "string"}}, ["message"]),
                    _definition("git_switch", "Переключить ветку снимка, create=true создаёт новую.",
                                {"branch": {"type": "string"}, "create": {"type": "boolean"}}, ["branch"])])
        return definitions

    def _git(self, name, args):
        if "path" in args:
            safe_relative(args["path"])
        for flag in ("staged", "create"):
            if flag in args and type(args[flag]) is not bool:
                raise ValueError()
        if name == "git_status":
            argv = ["status", "--short", "--branch"]
        elif name == "git_log":
            argv = ["log", "-20", "--oneline", "--decorate"]
        elif name == "git_diff":
            argv = ["diff", *(["--cached"] if args.get("staged") else []), "--"]
            if "path" in args:
                argv.append(args["path"])
        elif name == "git_show":
            commit = args.get("commit", "HEAD")
            if commit != "HEAD" and not re.fullmatch(r"[a-fA-F0-9]{4,40}", commit):
                raise ValueError()
            argv = ["show", commit, "--"]
        elif name == "git_stage":
            argv = ["add", "--", args["path"]]
        elif name == "git_commit":
            message = args["message"]
            if not isinstance(message, str) or not message.strip() or len(message) > 4096:
                raise ValueError()
            argv = ["commit", "-m", message]
        else:
            branch = args["branch"]
            if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._/-]{0,127}", branch):
                raise ValueError()
            argv = ["switch", *(["-c"] if args.get("create") else []), branch]
        return self.backend.git_command(argv)

    def execute(self, name: str, arguments: dict) -> dict:
        if not isinstance(arguments, dict):
            return {"ok": False, "error": "Arguments must be an object"}
        schemas = {d["function"]["name"]: d["function"]["parameters"] for d in self.definitions}
        if name not in schemas:
            return {"ok": False, "error": "Tool unavailable in this profile"}
        schema = schemas[name]
        if set(arguments) - set(schema["properties"]) or not set(schema["required"]) <= set(arguments):
            return {"ok": False, "error": "Invalid tool arguments"}
        try:
            if name.startswith("git_"):
                return self._git(name, arguments)
            if name == "run_shell":
                return self.backend.shell(arguments["command"], shell=arguments.get("shell", "bash"))
            parameters = dict(arguments)
            if name == "read_file":
                if self.remaining_read_bytes <= 0:
                    return {"ok": False, "error": "Read budget exhausted"}
                parameters["max_bytes"] = min(16384, self.remaining_read_bytes)
            result = self.backend.file_operation(name, parameters, WORKER)
            if name == "read_file" and result.get("ok"):
                content = result.get("content")
                if not isinstance(content, str):
                    return {"ok": False, "error": "Invalid read result"}
                size = len(content.encode("utf-8"))
                if size > self.remaining_read_bytes:
                    return {"ok": False, "error": "Container exceeded read budget"}
                self.remaining_read_bytes -= size
                result["remaining_read_bytes"] = self.remaining_read_bytes
            return result
        except (SandboxError, TypeError, ValueError, UnicodeError):
            return {"ok": False, "error": "Sandbox operation rejected or Docker unavailable"}
