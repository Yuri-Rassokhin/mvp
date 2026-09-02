import ast
import asyncio
from rich.console import Console
import os
from platform import node
import sys
import inspect
import importlib.util
from fastapi import FastAPI, Response
from fastapi.concurrency import run_in_threadpool
from pydantic import create_model
import yaml
from fastapi.middleware.cors import CORSMiddleware
import json
from pathlib import Path
import socket
import uvicorn
import types
from typing import get_type_hints, Any

from . import ast_processor



# Read config with excluded subdirectories such as venv, etc
def get_excluded_dirs() -> set:
    """
    Читает список игнорируемых директорий из ~/.mvp/exclude.
    Возвращает множество (set) названий папок.
    """
    # Базовые исключения, которые спасут от сканирования тяжелых папок по умолчанию
    excludes = {".git", "venv", ".venv", "env", "__pycache__", "node_modules"}

    exclude_file = Path.home() / ".mvp" / "exclude"
    if exclude_file.exists():
        with open(exclude_file, "r") as f:
            for line in f:
                cleaned = line.strip()
                if cleaned and not cleaned.startswith("#"):
                    excludes.add(cleaned.strip("/"))

    return excludes

# Return list of files with endpoint functions
def find_candidate_files(component_dir, allowed_funcs):
    excludes = get_excluded_dirs()
    candidates = []
    
    for root, dirs, files in os.walk(component_dir):
        # Отсекаем ненужные папки, чтобы os.walk в них даже не заходил
        dirs[:] = [d for d in dirs if d not in excludes]
        
        for filename in files:
            if filename.endswith(".py"):
                path = os.path.join(root, filename)
                try:
                    with open(path, "r") as f:
                        tree = ast.parse(f.read(), filename=path)
                        for node in ast.walk(tree):
                            if isinstance(node, ast.FunctionDef) and node.name in allowed_funcs:
                                candidates.append(path)
                                break
                except Exception as e:
                    print(f"ERROR: Failed to parse {path}: {e}")
                    
    return candidates

def load_module_from_ast(filepath, module_name, tree):
    # Компилируем AST в байт-код
    code_obj = compile(tree, filename=filepath, mode='exec')
    
    # Создаем объект модуля
    module = types.ModuleType(module_name)
    module.__file__ = str(filepath)
    module.__name__ = module_name
    
    # Регистрируем в sys.modules, чтобы импорты работали
    sys.modules[module_name] = module
    
    # Выполняем код в пространстве имен модуля
    exec(code_obj, module.__dict__)
    return module

def process_and_load_module(filepath, component_root):
    file_dir = str(Path(filepath).parent.resolve())
    
    # === ИДЕАЛЬНАЯ НАСТРОЙКА ПУТЕЙ ИМПОРТА (PRO EXTENDED) ===
    # 1. Аккуратно удаляем старые записи, если они есть, чтобы обновить приоритеты
    if component_root in sys.path:
        sys.path.remove(component_root)
    if file_dir in sys.path:
        sys.path.remove(file_dir)
        
    # 2. Выстраиваем железобетонный порядок поиска:
    # Приоритет 2 (sys.path[1]): Корень репозитория (Project Root)
    # Это позволит находить абсолютные пути: from src.config import CACHE_TTL
    sys.path.insert(0, component_root)
    
    # Приоритет 1 (sys.path[0]): Директория самого файла
    # Это позволит находить соседние файлы: from cluster_naming import cluster_naming
    sys.path.insert(0, file_dir)

    # 1. Читаем файл
    with open(filepath, "r") as f:
        source = f.read()
    
    # 2. Parse
    tree = ast.parse(source, filename=filepath)
    
    # 3. Security check
    check_ast_safe(tree, filepath)

    # 4. Modify AST
    tree = ast_processor.process_tree(tree, filepath)
    
    # 5. Unique module name
    rel_path = Path(filepath).relative_to(component_root)
    module_name = "dynamic." + ".".join(rel_path.with_suffix("").parts)
    
    # 6. Load
    return load_module_from_ast(filepath, module_name, tree)

# Вспомогательная проверка AST (без чтения файла)
def check_ast_safe(tree, filepath):
    console = Console(force_terminal=True, width=10000)
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Pass)):
            continue
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            if isinstance(node.value, (ast.Constant, ast.List, ast.Dict, ast.Tuple)):
                continue
        try:
            offending_code = ast.unparse(node)
            console.print(f"[yellow]WARN: Unsafe global code in {filepath}:[/yellow]")
            console.print(f"\n[yellow][italic]{offending_code}[/italic][/yellow]\n")
        except Exception:
            console.print(f"[yellow]WARN: Unsafe global code in {filepath}: {node}[/yellow]")
        console.print(f"[yellow]WARN: Only imports, function definitions, and simple constant assignments are safe at the global level[/yellow]")
        return False
    return True

# Измененная сигнатура: принимаем endpoints_config (dict) вместо allowed_funcs (set)
def scan_and_import_endpoints(component_dir: str, endpoints_config: dict, start_funcs: list, app: FastAPI, component_root: str):
    allowed_funcs = set(endpoints_config.keys())
    candidate_files = find_candidate_files(component_dir, allowed_funcs)
    modules = []

    console = Console(force_terminal=True, width=10000)
    activated_funcs = set()

    for filepath in candidate_files:
        module = process_and_load_module(filepath, component_root)
        if not module:
            print(f"ERROR: Skipping unsafe file {filepath}")
            continue

        modules.append(module)

        for fname in start_funcs:
            if hasattr(module, fname):
                try:
                    getattr(module, fname)()
                    print(f"INFO: Start function '{fname}' executed from {filepath}")
                except Exception as e:
                    console.print(f"[red]ERROR: Start function '{fname}' failed in {filepath}: {e}[/red]")
                    raise RuntimeError(f"Contract violation: start function '{fname}' failed in {filepath}: {e}")

        for name, func in inspect.getmembers(module, inspect.isfunction):
            if name in allowed_funcs:
                original_func = inspect.unwrap(func)
                
                # --- ИСТИННОЕ ИЗВЛЕЧЕНИЕ ТИПОВ ---
                # Используем globalns=module.__dict__, чтобы typing смог развернуть ForwardRef
                # и найти Pydantic-модели, определенные в динамическом модуле.
                try:
                    hints = get_type_hints(original_func, globalns=module.__dict__)
                except Exception as e:
                    print(f"WARN: Failed to evaluate type hints for {name}: {e}")
                    hints = {}

                sig = inspect.signature(original_func)
                
                fields = {}
                for param_name, param in sig.parameters.items():
                    ann = hints.get(param_name, Any)
                    default_val = param.default if param.default != inspect._empty else ...
                    fields[param_name] = (ann, default_val)
                Model = create_model(f"{name.title()}Input", **fields)

                # Вытаскиваем готовый Pydantic класс прямо из распарсенных подсказок!
                response_model = hints.get("return", None)

                def make_endpoint(target_func, resp_model, ep_name, docstring):
                    async def endpoint_handler(data: Model):
                        payload_dict = data.model_dump() if hasattr(data, 'model_dump') else data.dict()

                        if inspect.iscoroutinefunction(target_func):
                            return await target_func(**payload_dict)
                        return await run_in_threadpool(target_func, **payload_dict)
                    
                    # Физически подменяем аннотации для FastAPI!
                    endpoint_handler.__annotations__ = {'data': Model}
                    if resp_model:
                        endpoint_handler.__annotations__['return'] = resp_model
                        
                    # Маскируем хендлер под оригинальную функцию
                    endpoint_handler.__name__ = ep_name
                    endpoint_handler.__doc__ = docstring
                    
                    return endpoint_handler

                ep_config = endpoints_config.get(name, {})
                openapi_extra = {}
                if "visual" in ep_config:
                    openapi_extra["x-visual-type"] = ep_config["visual"].get("type")
                    openapi_extra["x-visual-title"] = ep_config["visual"].get("title")
                    openapi_extra["x-visual-comment"] = ep_config["visual"].get("comment")

                app.post(
                    f"/{name}", 
                    name=name, 
                    response_model=response_model,
                    openapi_extra=openapi_extra if openapi_extra else None
                )(make_endpoint(func, response_model, name, original_func.__doc__))

                activated_funcs.add(name)
                print(f"INFO: Endpoint /{name} activated from {filepath} (visibility: {ep_config.get('visibility', 'public')})")

    missing_funcs = allowed_funcs - activated_funcs
    for func_name in missing_funcs:
        console.print(f"[red]ERROR: Endpoint '{func_name}' is promised in contract, but missing in codebase[/red]")
        raise RuntimeError(f"Contract violation: endpoint '{func_name}' promised in contract, but missing in codebase")

    return modules
