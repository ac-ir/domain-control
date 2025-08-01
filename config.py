import os, re, sys
from loguru import logger
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict
from typing import Dict, List, Any, get_origin, get_args # Added get_origin, get_args for generic type checking
from aiohttp_socks import ChainProxyConnector

# Initialize cfg at the module level so it's always available for import.
# It will be populated later by main_cli_entry_point.
cfg = None 

def setup_logging(log_level, enable_file_log=True):
    """Configure the loguru logger with specified settings.
    Args:
        log_level (str): The logging level (TRACE, DEBUG, INFO, SUCCESS, WARNING, ERROR, CRITICAL)
        enable_file_log (bool): Whether to enable file logging"""
    logger.remove()

    # Adding RESULT log level
    logger.level("RESULT", no=25, color="<magenta>", icon="✨")
    def custom_result_method(message, *args, **kwargs):
        logger.log("RESULT", message, *args, **kwargs)
    setattr(logger, "result", custom_result_method)

    # Adding INLINE log level
    logger.level("INLINE", no=21, color="<cyan>", icon="")
    def inline_sink(message):
        print(message.rstrip('\n'), end='', flush=True)
    
    # --- CHANGE THIS LINE ---
    def filter_only_inline(record): # Define a new filter
        return record["level"].name == "INLINE"

    logger.add(inline_sink, level="INLINE", format="{message}", filter=filter_only_inline) # Add the filter here
    # --- END CHANGE ---

    def inline(self, message, *args, **kwargs):
        self.log("INLINE", message, *args, **kwargs)
    setattr(logger, "inline", inline.__get__(logger))

    log_level_upper = log_level.upper() # Defined once

    if enable_file_log:
        logger.add("analyzer.log", rotation="10 MB", retention="7 days", level=log_level_upper, # Use log_level_upper
             format="{time:YYYY-MM-DD HH:mm:ss} | {level} | {name}:{function}:{line} | {message}"
         )
    if log_level_upper == 'RESULT': # Use log_level_upper
        logger.remove()
        logger.add(sys.stdout, level="RESULT",format="{message}") # Explicitly use "RESULT" level
    else:
        def filter_out_result_unless_explicitly_set(record):
            return record["level"].name not in ("RESULT", "INLINE")
        logger.add(
            sys.stderr,
            level=log_level_upper, # Use log_level_upper
            format="<green>{time:HH:mm:ss}</green> <level>| {level} | {name}:{function}:{line} |</level> {message}",
            filter=filter_out_result_unless_explicitly_set # Apply the filter
        )
    return logger
# log = setup_logging(log_level=args.log_level, enable_file_log=args.no_file_log)

async def get_proxy_connector(cfg_instance: Any):
    """
    Configures and returns an aiohttp_proxy.ProxyConnector based on cfg settings.
    Returns None if no proxy is configured or if an error occurs during configuration.
    This function uses the globally configured 'log' object.
    """
    cfg = cfg_instance
    if hasattr(cfg, 'PROXY') and cfg.PROXY:
        try:
            proxies = [cfg.PROXY]
            connector = ChainProxyConnector.from_urls(proxies)

            if connector:
                
                return connector
            else:
                log.warning(f"No proxy configured or available. Proceeding without a proxy.")
                return None
        except Exception as e:
            log.error(f"An unexpected error occurred during proxy configuration: {e}. Proceeding without a proxy.")
            return None
    else:
        log.warning("No proxy configuration found in cfg. Proceeding without a proxy.")
        return None


def get_env_file_path(calling_file_path: str) -> str:
    """
    Определяет абсолютный путь к env_vars.sh, расположенному в корне проекта.
    Предполагается, что env_vars.sh находится в директории на один или два уровня выше
    вызывающего файла (в зависимости от того, находится ли вызывающий файл в корне
    или в поддиректории 'modules/').
    """
    abs_path = os.path.abspath(calling_file_path)
    current_dir = os.path.dirname(abs_path)

    # Простая эвристика: если текущая директория называется 'modules',
    # то корень проекта на один уровень выше. Иначе, текущая директория - это корень.
    if current_dir.endswith(os.path.sep + 'modules'):
        project_root = os.path.dirname(current_dir)
    else:
        project_root = current_dir
    
    env_path = os.path.join(project_root, 'env_vars.sh')
    env_example_path = os.path.join(project_root, 'env_vars.sh.example')

    if os.path.exists(env_path):
        return env_path
    elif os.path.exists(env_example_path):
        return env_example_path
    else:
        return env_path

class DynamicEnvConfig:
    """
    Класс, который динамически загружает переменные из файла env_vars.sh
    или из системных переменных окружения и делает их доступными как атрибуты.
    """
    def __init__(self, env_file: str | None = None, logger=None): # <-- ИЗМЕНЕНИЕ ЗДЕСЬ
        self._data = {} # Внутренний словарь для хранения загруженных переменных
        if logger is None: # Если логгер не был явно передан (что не должно происходить в __main__.py)
            self.log = logger # Используем глобальный логгер loguru по умолчанию, если не передан
            self.log.warning("DynamicEnvConfig initialized without an explicit logger. Using default loguru logger.")
        else:
            self.log = logger
        
        # Если env_file указан, сначала загружаем из него
        if env_file and os.path.exists(env_file):
            self._load_from_file(env_file)
        
        # Затем загружаем/перезаписываем из os.environ, чтобы учесть системные переменные
        # и переменные, установленные другими способами (например, напрямую из shell)
        for key, value in os.environ.items():
            self._data[key] = value

    def _load_from_file(self, file_path: str):
        """Парсит .sh файл и загружает переменные в os.environ и во внутренний словарь."""
        self.log.debug(f"Attempting to load environment variables from file: {file_path}")
        try:
            with open(file_path, 'r', encoding='utf-8') as f:
                for line_num, raw_line in enumerate(f, 1): # Добавляем нумерацию строк для отладки
                    line = raw_line.strip()

                    if not line or line.startswith('#'):
                        continue

                    # Удаляем 'export ' префикс, если он есть
                    if line.startswith('export '):
                        line = line[len('export '):]
                        self.log.trace(f"Removed 'export' prefix. Line: '{line}'")

                    # Используем re.match для более надежного парсинга VAR=VALUE
                    match = re.match(r'([A-Za-z_][A-Za-z0-9_]*)=(.*)', line)
                    if match:
                        key = match.group(1)
                        value = match.group(2)
                        
                        # Удаляем кавычки вокруг значения
                        if value.startswith(("'", '"')) and value.endswith(("'", '"')):
                            value = value[1:-1]
                        
                        os.environ[key] = value # Сохраняем в os.environ
                        self._data[key] = value # И во внутренний словарь
                        self.log.debug(f"Successfully loaded env var: {key}") # Логируем успешный парсинг
                    else:
                        self.log.warning(f"Line {line_num} did not match expected VAR=VALUE format: '{raw_line.strip()}'") # Логируем, если строка не соответствует формату

            self.log.info(f"Finished loading environment variables from {file_path}")
        except FileNotFoundError:
            self.log.error(f"Environment file not found at {file_path}")
        except Exception as e:
            self.log.error(f"Error parsing environment file {file_path}: {e}")

    def __getattr__(self, name: str) -> str:
        if name in self._data:
            return self._data[name]
        elif name in os.environ:
            return os.environ[name]
        raise AttributeError(f"'{self.__class__.__name__}' object has no attribute '{name}'. "
                             f"Check your env_vars.sh file or environment variables.")

    def __setattr__(self, name: str, value: str):
        """
        Позволяет устанавливать атрибуты и обновлять os.environ.
        """
        if name == '_data' or name == 'log': # Разрешаем установку внутренних атрибутов
            super().__setattr__(name, value)
        else:
            self._data[name] = value
            os.environ[name] = str(value) # Убедимся, что в os.environ значение всегда строка

    def __repr__(self) -> str:
        """Представление объекта для отладки."""
        # Для безопасности не выводим все ключи, если их очень много или они чувствительны.
        # Можете адаптировать этот вывод.
        return f"{self.__class__.__name__}({len(self._data)} variables loaded)"

    def __str__(self) -> str:
        # Для более подробного вывода (но будьте осторожны с чувствительными данными!)
        # return json.dumps(self._data, indent=2, ensure_ascii=False)
        return self.__repr__()

###=== Automatic Argument CLI parser

import argparse, argcomplete, inspect, sys, json, importlib, traceback, math
from argparse import RawTextHelpFormatter
from argcomplete.completers import EnvironCompleter


# --- Helper function for parsing filter strings (NOW IN config.py) ---
def parse_filter_string(filter_str: str) -> Dict[str, str]:
    """
    Parses a single filter string like 'type:value' into a dictionary {'type': 'type', 'value': 'value'}.
    Raises ValueError if the format is invalid.
    """
    if ':' in filter_str:
        filter_type, filter_value = filter_str.split(':', 1)
        return {'type': filter_type, 'value': filter_value}
    else:
        raise ValueError(f"Invalid filter format: '{filter_str}'. Expected 'type:value'.")

def parse_dict_string(dict_str: str) -> Dict[str, Any]:
    """
    Parses a single string like 'key1=value1,key2=value2' into a dictionary.
    Handles various value types (int, float, bool, str).
    Raises ValueError if the format is invalid.
    """
    result = {}
    pairs = dict_str.split(',')
    for pair in pairs:
        if '=' in pair:
            key, value_str = pair.split('=', 1)
            key = key.strip()
            value_str = value_str.strip()

            # Attempt to convert value to appropriate type
            if value_str.lower() == 'true':
                value = True
            elif value_str.lower() == 'false':
                value = False
            elif value_str.isdigit():
                value = int(value_str)
            elif value_str.replace('.', '', 1).isdigit(): # Check for float
                value = float(value_str)
            else:
                value = value_str # Keep as string if no other type matches
            
            result[key] = value
        else:
            raise ValueError(f"Invalid dictionary format: '{pair}'. Expected 'key=value'.")
    return result


def create_cli_parser(cli_module, global_args_definitions=None, subcommand_args_definitions=None):
    """
    Generates and returns an argparse parser object along with the
    subparsers and exposed objects from the calling script.

    The calling script can then add more arguments/subcommands before parsing.

    Args:
        cli_module: The module object of the script calling this function (e.g., sys.modules[__name__]).
                    Its functions and classes will be exposed as CLI commands.
        global_args_definitions (list, optional): A list of tuples, where each tuple represents
                                                  (arg_name_or_flags, kwargs_dict) for parser.add_argument().
                                                  These arguments will be added to the main parser.
        subcommand_args_definitions (list, optional): A list of tuples, where each tuple represents
                                                      (arg_name_or_flags, kwargs_dict) for subcmd.add_argument().
                                                      These arguments will be added to every generated subcommand.

    Returns:
        tuple: A tuple containing (parser, cmd_subparsers, exposed_objects).
               - parser: The main argparse.ArgumentParser instance.
               - cmd_subparsers: The argparse._SubParsersAction instance for adding new commands.
               - exposed_objects: A dictionary mapping command names to their callable objects.
    """
    if global_args_definitions is None:
        global_args_definitions = []
    if subcommand_args_definitions is None:
        subcommand_args_definitions = []

    # Add the --proxy argument to global_args_definitions here
    # It will be processed by main_cli_entry_point
    global_args_definitions.append(
        (['--proxy'], {'help': 'socks5h://user:password@host:port (Use empty string or "None" to disable)', 'metavar': 'PROXY_URL', 'nargs': '?', 'const': ''})
    )

    exposed_objects = {}

    # Add functions and classes from the calling script itself to exposed_objects
    for name, obj in inspect.getmembers(cli_module):
        # Exclude internal/magic attributes and ensure it's from this module
        if (inspect.isfunction(obj) or inspect.isclass(obj)) and \
           not name.startswith('__') and \
           obj.__module__ == cli_module.__name__:
            exposed_objects[name] = obj

    parser = argparse.ArgumentParser(formatter_class=RawTextHelpFormatter)
    argcomplete.autocomplete(parser)

    # Add global arguments to the main parser
    for args, kwargs in global_args_definitions:
        # Escape '%' in help messages if present
        if 'help' in kwargs and kwargs['help']:
            kwargs['help'] = kwargs['help'].replace('%', '%%')
        parser.add_argument(*args, **kwargs).completer = EnvironCompleter


    separator = "+"
    cmd_subparsers = parser.add_subparsers(title='subcommands', dest='cmd', description="Subcommands to run", help="\nAll commands to run:\n\n")
    # The --proxy argument is no longer added here; it's a global argument now.

    # Generate subcommands for classes and functions
    for name, obj in exposed_objects.items():
        ### Generate subcmds for class+func
        if inspect.isclass(obj):
            doc = inspect.getdoc(obj)
            if doc:
                doc = doc.replace('%', '%%')
            init_params = []
            for class_name, class_obj in inspect.getmembers(obj):
                if inspect.isfunction(class_obj):
                    if class_name == "__init__":
                        continue
                    elif '__' == class_name[0:2]:
                        continue
                    else:
                        cmd_name = '{}{}{}'.format(obj.__name__, separator, class_name)
                    doc_class_method = inspect.getdoc(class_obj)
                    if doc_class_method:
                        doc_class_method = doc_class_method.replace('%', '%%')
                    subcmd = cmd_subparsers.add_parser(cmd_name, help=doc_class_method, description=doc_class_method, formatter_class=RawTextHelpFormatter)

                    # Add common subcommand arguments
                    for args, kwargs in subcommand_args_definitions:
                        if 'help' in kwargs and kwargs['help']:
                            kwargs['help'] = kwargs['help'].replace('%', '%%')
                        subcmd.add_argument(*args, **kwargs).completer = EnvironCompleter

                    for param_name, param in inspect.signature(class_obj).parameters.items():
                        if param_name not in ['args', 'kwargs', 'self']:
                            annotation = param.annotation
                            type_ = str # Default type
                            help_ = ''
                            extra_argparse_kwargs = {} # Dictionary to hold nargs, choices, etc.

                            if isinstance(annotation, tuple):
                                # Check for the (type, help, kwargs) structure
                                if len(annotation) == 3 and isinstance(annotation[2], dict):
                                    type_ = annotation[0] # The actual type annotation, e.g., List[Dict[str, str]]
                                    help_ = annotation[1]
                                    extra_argparse_kwargs = annotation[2]
                                # Check for the (type, help) structure
                                elif len(annotation) == 2 and isinstance(annotation[0], type) and isinstance(annotation[1], str):
                                    type_ = annotation[0]
                                    help_ = annotation[1]
                                # Fallback for old tuple help format (single help string)
                                else:
                                    for item in annotation:
                                        if isinstance(item, type):
                                            type_ = item
                                        elif isinstance(item, str):
                                            help_ = item
                            elif isinstance(annotation, type):
                                type_ = annotation
                            elif get_origin(annotation) is not None: # This handles all generics, e.g., Dict, List, Union
                                type_ = annotation # Keep the full generic type for comparison
                            else: # Default to str if no specific annotation or unrecognized format
                                type_ = str

                            # Determine the argparse 'type' parameter based on the determined Python type
                            # Initialize with `str` as a common default, then override below for specific types.
                            argparse_type_to_assign = str 
                            
                            origin = get_origin(type_)
                            args = get_args(type_)

                            # Handle specific dictionary types
                            if type_ == Dict[str, str]:
                                help_ += " (format: 'key:value')"
                                argparse_type_to_assign = parse_filter_string
                            elif origin is Dict: # Generic Dict (e.g., Dict[str, int])
                                help_ += " (format: 'key1=value1,key2=value2')"
                                argparse_type_to_assign = parse_dict_string
                            # Handle lists, especially lists of dictionaries
                            elif origin is List and args:
                                list_item_type = args[0] # Get the type of items in the list
                                list_item_origin = get_origin(list_item_type)
                                list_item_args = get_args(list_item_type)

                                if list_item_origin is Dict: # Handle any List[Dict] (including List[Dict[str, str]])
                                    help_ += " (each item format: 'key=value')" # Always use 'key=value' for list of dicts
                                    argparse_type_to_assign = parse_dict_string # This will be called for each string in the list
                                else:
                                    # For other lists (e.g., List[int]), the underlying type is parsed by argparse
                                    if isinstance(list_item_type, type): # Check if the list item type is a simple type (e.g., int, float, str)
                                        argparse_type_to_assign = list_item_type
                                    else: # Fallback for more complex list item types if needed
                                        argparse_type_to_assign = str # Default to string if we can't determine a specific parser for list item
                            elif isinstance(type_, type): # For simple non-generic types (int, float, bool, str)
                                argparse_type_to_assign = type_
                            
                            help_ += f"\nType: {type_.__name__ if hasattr(type_, '__name__') else str(type_)} "

                            default_ = param.default
                            arg_kwargs = {}

                            if param.default != inspect.Parameter.empty:
                                help_ += f'\nDefault: {default_}' + '\n\n'
                                arg_kwargs.update(metavar='\b', help=help_.replace('%', '%%'), default=default_)
                            else:
                                help_ = '* ' + help_ + '\n\n'
                                arg_kwargs.update(metavar='\b', help=help_.replace('%', '%%'), required=True)

                            arg_kwargs['type'] = argparse_type_to_assign # Assign the determined parser or original type

                            # Merge with extra_argparse_kwargs from annotation
                            arg_kwargs.update(extra_argparse_kwargs)


                            subcmd.add_argument(f'--{param_name}', **arg_kwargs).completer = EnvironCompleter
                            # Store full arg_kwargs for init params to preserve nargs, etc.
                            if class_obj.__name__ == '__init__':
                                init_params.append([f'--{param_name}', arg_kwargs])


                    if class_obj.__name__ != '__init__':
                        for params in init_params:
                            # Re-escape help for init_params, as they might be used for other methods
                            # The arg_kwargs already contains the full dictionary including extra_argparse_kwargs
                            if 'help' in params[1]:
                                escaped_help = params[1]['help'].replace('%', '%%')
                                params[1]['help'] = escaped_help # Update the help string within the dict
                            subcmd.add_argument(params[0], **params[1]).completer = EnvironCompleter

        ### Generate subcmd for functions
        elif inspect.isfunction(obj):
            doc = inspect.getdoc(obj)
            if doc:
                doc = doc.replace('%', '%%')
            subparser = cmd_subparsers.add_parser(name, help=doc, description=doc, formatter_class=RawTextHelpFormatter)

            # Add common subcommand arguments
            for args, kwargs in subcommand_args_definitions:
                if 'help' in kwargs and kwargs['help']:
                    kwargs['help'] = kwargs['help'].replace('%', '%%')
                subparser.add_argument(*args, **kwargs).completer = EnvironCompleter

            for param_name, param in inspect.signature(obj).parameters.items():
                if param_name not in ['args', 'kwargs', 'self']:
                    annotation = param.annotation
                    type_ = str # Default type
                    help_ = ''
                    extra_argparse_kwargs = {} # Dictionary to hold nargs, choices, etc.

                    if isinstance(annotation, tuple):
                        # Check for the (type, help, kwargs) structure
                        if len(annotation) == 3 and isinstance(annotation[2], dict):
                            type_ = annotation[0] if isinstance(annotation[0], type) else str
                            help_ = annotation[1]
                            extra_argparse_kwargs = annotation[2]
                        # Check for the (type, help) structure
                        elif len(annotation) == 2 and isinstance(annotation[0], type) and isinstance(annotation[1], str):
                            type_ = annotation[0]
                            help_ = annotation[1]
                        # Fallback for old tuple help format (single help string)
                        else:
                            for item in annotation:
                                if isinstance(item, type):
                                    type_ = item
                                elif isinstance(item, str):
                                    help_ = item
                    elif isinstance(annotation, type):
                        type_ = annotation
                    elif get_origin(annotation) is not None: # This handles all generics, e.g., Dict, List, Union
                        type_ = annotation # Keep the full generic type for comparison
                    else: # Default to str if no specific annotation or unrecognized format
                        type_ = str

                    # Determine the argparse 'type' parameter based on the determined Python type
                    # Initialize with `str` as a common default, then override below for specific types.
                    argparse_type_to_assign = str 
                    
                    origin = get_origin(type_)
                    args = get_args(type_)

                    # Handle specific dictionary types
                    if type_ == Dict[str, str]:
                        help_ += " (format: 'key:value')"
                        argparse_type_to_assign = parse_filter_string
                    elif origin is Dict: # Generic Dict (e.g., Dict[str, int])
                        help_ += " (format: 'key1=value1,key2=value2')"
                        argparse_type_to_assign = parse_dict_string
                    # Handle lists, especially lists of dictionaries
                    elif origin is List and args:
                        list_item_type = args[0]
                        list_item_origin = get_origin(list_item_type)
                        list_item_args = get_args(list_item_type)

                        if list_item_origin is Dict: # Handle any List[Dict] (including List[Dict[str, str]])
                            help_ += " (each item format: 'key=value')" # Always use 'key=value' for list of dicts
                            argparse_type_to_assign = parse_dict_string # This will be called for each string in the list
                        else:
                            # For other lists (e.g., List[int]), the underlying type is parsed by argparse
                            if isinstance(list_item_type, type): # Check if the list item type is a simple type (e.g., int, float, str)
                                argparse_type_to_assign = list_item_type
                            else: # Fallback for more complex list item types if needed
                                argparse_type_to_assign = str # Default to string if we can't determine a specific parser for list item
                    elif isinstance(type_, type): # For simple non-generic types (int, float, bool, str)
                        argparse_type_to_assign = type_
                    
                    help_ += f"\nType: {type_.__name__ if hasattr(type_, '__name__') else str(type_)} "
                    default_ = param.default
                    arg_kwargs = {}

                    if param.default != inspect.Parameter.empty:
                        help_ += f'\nDefault: {default_}' + '\n\n'
                        arg_kwargs.update(metavar='\b', help=help_.replace('%', '%%'), default=default_)
                    else:
                        help_ = '* ' + help_ + '\n\n'
                        arg_kwargs.update(metavar='\b', help=help_.replace('%', '%%'), required=True)

                    arg_kwargs['type'] = argparse_type_to_assign # Assign the determined parser or original type

                    # Merge with extra_argparse_kwargs from annotation
                    arg_kwargs.update(extra_argparse_kwargs)

                    subparser.add_argument(f'--{param_name}', **arg_kwargs).completer = EnvironCompleter
    return parser, cmd_subparsers, exposed_objects


# This function encapsulates the common CLI entry point logic
def main_cli_entry_point(cli_module, global_args_definitions=None, subcommand_args_definitions=None):
    """
    Centralized CLI entry point for modules.
    Handles argument parsing, environment loading, and command execution.
    """
    parser, cmd_subparsers, exposed_objects = create_cli_parser(
        cli_module=cli_module,
        global_args_definitions=global_args_definitions,
        subcommand_args_definitions=subcommand_args_definitions
    )

    args_tuple = parser.parse_known_args()
    parsed_args_namespace = args_tuple[0]
    unknown_args = args_tuple[1]
    parsed_args = vars(parsed_args_namespace)

    kwargs = {}
    if len(unknown_args) % 2 != 0:
        print("Error: Unrecognized arguments provided without values.")
        parser.print_help()
        sys.exit(1)
    for k in range(0, len(unknown_args), 2):
        key = unknown_args[k]
        value = unknown_args[k+1]
        if key.startswith('--'):
            kwargs[key[2:]] = value
        elif key.startswith('-'):
            kwargs[key[1:]] = value
        else:
            print(f"Error: Unexpected argument format: {key}")
            parser.print_help()
            sys.exit(1)

    # START CONFIG LOADING (assuming setup_logging and DynamicEnvConfig are in config.py)
    env_file_local = get_env_file_path(cli_module.__file__) 
    log_level = parsed_args.get('log_level', 'INFO')
    enable_file_log = not parsed_args.get('no_file_log', False)
    
    # Ensure loguru logger is configured for this entry point
    global log # Declare log as global to update the module-level loguru logger
    log = setup_logging(log_level=log_level, enable_file_log=enable_file_log)

    try:
        global cfg # This now refers to the 'cfg' initialized at the top of the module
        cfg = DynamicEnvConfig(env_file=env_file_local, logger=log)
        log.info(f"{cli_module.__name__}: Configuration loaded.")

        # Handle the --proxy argument here
        proxy_arg_value = parsed_args.get('proxy')
        if proxy_arg_value is not None:
            if proxy_arg_value.lower() == 'none' or proxy_arg_value == '':
                cfg.PROXY = None
                log.info("Proxy explicitly disabled.")
            else:
                cfg.PROXY = proxy_arg_value
                log.info(f"Proxy set to: {cfg.PROXY}")

    except Exception as e:
        log.critical(f"{cli_module.__name__}: Error initializing config: {e}")
        # sys.exit(1) # Don't exit, just log if config fails, for more graceful error handling

    # END CONFIG LOADING 


    # Helper function to execute a callable (function or method), handling async/sync.
    # Pass the actual 'cfg' global here
    def _execute_command_callable(callable_obj, all_parsed_and_unknown_args, log_name, loaded_config_obj): # Renamed to loaded_config_obj for clarity
        """
        Executes a given callable, handling whether it's a synchronous or asynchronous function.
        Logs the execution process and handles exceptions.
        Also passes the loaded configuration (loaded_config_obj) to the callable if it accepts it.
        """
        log.info(f"Preparing to execute {log_name}")
        try:
            # Filter arguments relevant to the callable's signature
            callable_signature = inspect.signature(callable_obj)
            args_for_callable = {
                k: v for k, v in all_parsed_and_unknown_args.items()
                if k in callable_signature.parameters
            }

            # --- SAFEGUARD FOR FILTERS ARGUMENT ---
            # Manually re-process 'filters' if it's a list of strings,
            # as argparse seems to be failing to apply the 'type' callable correctly with nargs='*'.
            if 'filters' in args_for_callable and isinstance(args_for_callable['filters'], list):
                processed_filters = []
                for item in args_for_callable['filters']:
                    if isinstance(item, str):
                        try:
                            # Use parse_dict_string because the input is 'key=value'
                            processed_filters.append(parse_dict_string(item))
                        except ValueError as ve:
                            log.warning(f"Could not parse filter string '{item}': {ve}. Keeping as string.")
                            processed_filters.append(item) # Keep original if parsing fails
                    else:
                        processed_filters.append(item) # Keep as is if already a dict or other type
                args_for_callable['filters'] = processed_filters
            # --- END SAFEGUARD ---

            # If the callable is a class's __init__ method (i.e., we are creating an instance)
            # or if the method itself expects 'cfg_instance', we pass it.
            # Note: The logic for passing cfg_instance to init is handled in main_cli_entry_point directly.
            if 'cfg_instance' in callable_signature.parameters:
                args_for_callable['cfg_instance'] = loaded_config_obj
            
            if inspect.iscoroutinefunction(callable_obj):
                # Ensure asyncio is imported if needed for async functions
                import asyncio 
                log.info(f"Running async {log_name}")
                asyncio.run(callable_obj(**args_for_callable))
            else:
                log.info(f"Running sync {log_name}")
                callable_obj(**args_for_callable)
        except Exception as e:
            log.critical(f"Error during execution of {log_name}: {e}")
            traceback.print_exc()
            sys.exit(1)
    # --- End _execute_command_callable ---

    log.debug(f"{cli_module.__name__} got args {parsed_args}")

    cmd = parsed_args.pop('cmd', None)
    separator = "+" 

    if cmd is None:
        parser.print_help()
        sys.exit(1)
    else:
        try:
            combined_args = {**parsed_args, **kwargs}

            if separator in cmd:
                # Handle class method execution
                class_name, func_name = cmd.split(separator)
                target_class = exposed_objects.get(class_name)
                if not target_class:
                    raise AttributeError(f"Class '{class_name}' not found in exposed objects.")

                log.debug(f"Instantiating class '{class_name}' with args: {combined_args}")
                
                # Filter arguments for class __init__ method
                init_signature = inspect.signature(target_class.__init__)
                args_for_init = {k: v for k, v in combined_args.items() if k in init_signature.parameters}
                
                # Pass the loaded cfg (the global variable) to the class's __init__
                instance = target_class(cfg_instance=cfg, **args_for_init)

                method_to_call = getattr(instance, func_name)
                
                _execute_command_callable(
                    callable_obj=method_to_call,
                    all_parsed_and_unknown_args=combined_args, # Pass combined args for method
                    log_name=f"class method: {class_name}.{func_name}",
                    loaded_config_obj=cfg # Pass the actual 'cfg' here
                )

            else:
                # Handle standalone function execution
                target_func = exposed_objects.get(cmd)
                if not target_func:
                    raise AttributeError(f"Function '{cmd}' not found in exposed objects.")
                
                _execute_command_callable(
                    callable_obj=target_func,
                    all_parsed_and_unknown_args=combined_args, # Pass combined args for function
                    log_name=f"function: {cmd}",
                    loaded_config_obj=cfg # Pass the actual 'cfg' here
                )

        except Exception as e:
            log.critical(f"Error preparing command '{cmd}': {e}")
            traceback.print_exc()
            sys.exit(1)


