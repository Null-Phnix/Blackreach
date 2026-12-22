"""
Blackreach Configuration Manager

Handles:
- API keys for different providers
- Default model settings
- User preferences
- Configuration validation
"""

import logging
import os
import re
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

from blackreach.exceptions import ConfigError, InvalidConfigError
from blackreach.provider_support import settings_errors

logger = logging.getLogger(__name__)

# Try to import keyring for secure credential storage
# Falls back to plaintext storage if keyring is not available
try:
    import keyring
    KEYRING_AVAILABLE = True
except ImportError:
    KEYRING_AVAILABLE = False

# Keyring service name for Blackreach
KEYRING_SERVICE = "blackreach"


# Read when a key is asked for and never copied into Config, which save() writes to disk.
API_KEY_VARIABLES = {
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "google": "GOOGLE_API_KEY",
    "xai": "XAI_API_KEY",
}


CONFIG_DIR = Path.home() / ".blackreach"
CONFIG_FILE = CONFIG_DIR / "config.yaml"
FIRST_RUN_MARKER = CONFIG_DIR / ".initialized"


@dataclass
class ProviderConfig:
    """Configuration for a single provider."""
    api_key: str = ""
    default_model: str = ""
    base_url: str = ""  # For custom endpoints
    max_tokens: int = 4096
    timeout_seconds: float = 60.0
    max_retries: int = 3  # Total attempts, including the first
    retry_delay: float = 1.0
    reasoning_effort: str = "low"
    api_mode: str = "auto"
    service_tier: str = "default"  # xAI only: "priority" is served sooner, at twice the token price
    num_gpu_layers: Optional[int] = None  # Ollama only: None lets Ollama choose

    def llm_settings(self) -> Dict[str, Any]:
        """Request settings shared with LLMConfig; credentials are passed separately."""
        return {name: getattr(self, name) for name in (
            "max_tokens", "timeout_seconds", "max_retries", "retry_delay", "reasoning_effort", "api_mode",
            "service_tier", "num_gpu_layers",
        )}


@dataclass
class Config:
    """Main configuration."""
    # Default provider
    default_provider: str = "ollama"

    # Provider configs
    ollama: ProviderConfig = field(default_factory=lambda: ProviderConfig(
        default_model="qwen2.5:7b"
    ))
    openai: ProviderConfig = field(default_factory=lambda: ProviderConfig(
        default_model="gpt-4o-mini"
    ))
    anthropic: ProviderConfig = field(default_factory=lambda: ProviderConfig(
        default_model="claude-sonnet-4-6"
    ))
    google: ProviderConfig = field(default_factory=lambda: ProviderConfig(
        default_model="gemini-2.5-flash"
    ))
    xai: ProviderConfig = field(default_factory=lambda: ProviderConfig(
        default_model="grok-4.7", reasoning_effort="high"
    ))

    # Agent settings
    headless: bool = False
    max_steps: int = 30
    download_dir: str = "./downloads"
    browser_type: str = "chromium"  # chromium, firefox, or webkit

    # UI settings
    verbose: bool = True
    show_thinking: bool = True


# Available models per provider
AVAILABLE_MODELS = {
    "ollama": [
        "qwen2.5:7b",
        "qwen2.5:14b",
        "llama3.2:3b",
        "llama3.1:8b",
        "mistral:7b",
        "phi3:mini",
        "gemma2:9b",
        "codellama:7b",
    ],
    "openai": [
        "gpt-6-luna",
        "gpt-6.1-sol",
        "gpt-6-astra",
        "gpt-6-sol",
        "gpt-5.6-luna",
        "gpt-5.6-sol",
        "gpt-5.6-terra",
        "gpt-4.1",
        "gpt-4.1-mini",
        "gpt-4o",
        "gpt-4o-mini",
        "gpt-4-turbo",
        "gpt-3.5-turbo",
    ],
    "anthropic": [
        "claude-sonnet-4-6",
        "claude-opus-4-6",
        "claude-haiku-4-5-20251001",
        "claude-3-5-sonnet-20241022",
        "claude-3-5-haiku-20241022",
    ],
    "google": [
        "gemini-3.1-pro-preview",
        "gemini-3-pro-preview",
        "gemini-3-flash-preview",
        "gemini-2.5-pro",
        "gemini-2.5-flash",
        "gemini-2.0-flash",
    ],
    "xai": [
        "grok-4.7",
        "grok-4.6",
        "grok-4.5",
        "grok-4.3",
        "grok-4-1-fast-reasoning",
        "grok-4-1-fast-non-reasoning",
        "grok-4-fast-reasoning",
        "grok-4-fast-non-reasoning",
        "grok-code-fast-1",
        "grok-3-mini",
        "grok-3",
    ],
}


def _env_api_key(provider: str) -> str:
    """Return the provider's key from the environment, or "" when none is set."""
    return os.environ.get(API_KEY_VARIABLES.get(provider, ""), "")


def _keyring_get(provider: str) -> Optional[str]:
    """Get API key from system keyring.

    Returns None if keyring is not available or key not found.
    """
    if not KEYRING_AVAILABLE:
        return None
    try:
        return keyring.get_password(KEYRING_SERVICE, f"api_key_{provider}")
    except Exception as e:  # Keyring backends raise varied exceptions
        logger.debug("Keyring get failed for %s: %s", provider, e)
        return None


def _keyring_set(provider: str, key: str) -> bool:
    """Store API key in system keyring.

    Returns True on success, False if keyring not available.
    """
    if not KEYRING_AVAILABLE:
        return False
    try:
        keyring.set_password(KEYRING_SERVICE, f"api_key_{provider}", key)
        return True
    except Exception as e:  # Keyring backends raise varied exceptions
        logger.debug("Keyring set failed for %s: %s", provider, e)
        return False


def _keyring_delete(provider: str) -> bool:
    """Delete API key from system keyring.

    Returns True on success, False if keyring not available or key not found.
    """
    if not KEYRING_AVAILABLE:
        return False
    try:
        keyring.delete_password(KEYRING_SERVICE, f"api_key_{provider}")
        return True
    except Exception as e:  # Keyring backends raise varied exceptions
        logger.debug("Keyring delete failed for %s: %s", provider, e)
        return False


def _load_problem(exc: Exception) -> str:
    """Name the file and line at fault. The text of the line can hold a key, so it is left out."""
    mark = getattr(exc, "problem_mark", None)
    if mark is not None:
        return f"{CONFIG_FILE} has a YAML error on line {mark.line + 1}, column {mark.column + 1}"
    return f"{CONFIG_FILE} could not be read ({type(exc).__name__})"


class ConfigManager:
    """Manages Blackreach configuration.

    API keys are stored securely using the system keyring when available.
    Falls back to plaintext YAML storage if keyring is not installed.
    """

    # Set when the file exists and was not loaded. The defaults in use then
    # must not be saved over it.
    _load_error: Optional[str] = None

    def __init__(self, use_keyring: bool = True):
        """Initialize ConfigManager.

        Args:
            use_keyring: Whether to use system keyring for API keys (default: True).
                         Falls back to YAML if keyring is not available.
        """
        self._config: Optional[Config] = None
        self._use_keyring = use_keyring and KEYRING_AVAILABLE
        self._ensure_config_dir()

    def _ensure_config_dir(self):
        """Create config directory if it doesn't exist."""
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)

    def load(self) -> Config:
        """Load configuration from file or create default.

        The result holds saved keys only: the system keyring's when it has one,
        else the file's. A key in the environment wins over both and is not in
        here. Use get_api_key() for the key to send.

        A file that cannot be read gives the defaults, and save() then refuses.
        """
        if self._config:
            return self._config

        if CONFIG_FILE.exists():
            try:
                with open(CONFIG_FILE) as f:
                    data = yaml.safe_load(f) or {}
                self._config = self._dict_to_config(data)
            except (OSError, yaml.YAMLError) as e:
                self._load_error = _load_problem(e)
                logger.warning("%s. Using default settings.", self._load_error)
                self._config = Config()
        else:
            self._config = Config()
            self.save()  # Create default config file

        self._load_keyring_keys()

        return self._config

    def _load_keyring_keys(self):
        """Load API keys from system keyring (P0-SEC: secure credential storage)."""
        if not self._config or not self._use_keyring:
            return

        for provider in ["openai", "anthropic", "google", "xai"]:
            # Migrate keys from old format ("{provider}_api_key") to new format ("api_key_{provider}")
            self._migrate_keyring_key(provider)

            key = _keyring_get(provider)
            if key:
                provider_config = getattr(self._config, provider)
                provider_config.api_key = key

    def _migrate_keyring_key(self, provider: str) -> None:
        """Migrate a keyring key from old format to new format if needed.

        Old format: "{provider}_api_key"  (e.g. "openai_api_key")
        New format: "api_key_{provider}"  (e.g. "api_key_openai")

        Copies the key to the new format and deletes the old entry.
        Only acts if the new key does not already exist.
        """
        if not KEYRING_AVAILABLE:
            return
        try:
            new_key = keyring.get_password(KEYRING_SERVICE, f"api_key_{provider}")
            if new_key:
                return  # New format already has a key, no migration needed
            old_key = keyring.get_password(KEYRING_SERVICE, f"{provider}_api_key")
            if old_key:
                # Copy to new format
                keyring.set_password(KEYRING_SERVICE, f"api_key_{provider}", old_key)
                # Remove old format entry
                try:
                    keyring.delete_password(KEYRING_SERVICE, f"{provider}_api_key")
                except Exception:
                    pass  # Old key deletion is best-effort
        except Exception:
            pass  # Migration is best-effort; don't break startup

    def save(self):
        """Replace the config file in one step, with mode 0600 for the keys it can hold.

        Raises:
            ConfigError: If the file on disk was not loaded, because saving
                would erase the settings and keys in it.
        """
        if self._load_error:
            raise ConfigError(
                f"Settings not saved. {self._load_error}, and saving would erase the keys in it. "
                "Fix or move that file, then start Blackreach again."
            )
        if not self._config:
            self._config = Config()

        data = self._config_to_dict(self._config)

        # Replace the file a symlink points to, not the link.
        target = os.path.realpath(CONFIG_FILE)
        # P0-SEC: mkstemp creates the file with mode 0600.
        descriptor, temp_path = tempfile.mkstemp(prefix=".config-", dir=os.path.dirname(target))
        try:
            with os.fdopen(descriptor, "w") as f:
                yaml.dump(data, f, default_flow_style=False, sort_keys=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp_path, target)
        except BaseException:
            os.unlink(temp_path)
            raise

    def _config_to_dict(self, config: Config) -> Dict[str, Any]:
        """Convert Config to dictionary for YAML.

        Security: API keys stored in keyring are NOT written to the config file.
        Only keys explicitly set via config file storage are persisted here.
        """
        # Helper to convert provider config, optionally masking API key
        def provider_to_dict(provider_config: ProviderConfig, provider_name: str) -> Dict[str, Any]:
            result = asdict(provider_config)
            # If key is in keyring, don't save to file
            if KEYRING_AVAILABLE:
                try:
                    keyring_key = keyring.get_password(KEYRING_SERVICE, f"api_key_{provider_name}")
                    if keyring_key:
                        result["api_key"] = ""  # Don't store in plaintext
                except Exception as e:  # Keyring backends raise varied exceptions
                    logger.debug("Keyring check failed for %s: %s", provider_name, e)
            return result

        return {
            "default_provider": config.default_provider,
            "providers": {
                "ollama": provider_to_dict(config.ollama, "ollama"),
                "openai": provider_to_dict(config.openai, "openai"),
                "anthropic": provider_to_dict(config.anthropic, "anthropic"),
                "google": provider_to_dict(config.google, "google"),
                "xai": provider_to_dict(config.xai, "xai"),
            },
            "agent": {
                "headless": config.headless,
                "max_steps": config.max_steps,
                "download_dir": config.download_dir,
                "browser_type": config.browser_type,
            },
            "ui": {
                "verbose": config.verbose,
                "show_thinking": config.show_thinking,
            }
        }

    def _dict_to_config(self, data: Dict[str, Any]) -> Config:
        """Convert dictionary to Config."""
        config = Config()

        config.default_provider = data.get("default_provider", "ollama")

        providers = data.get("providers", {})
        for name in ["ollama", "openai", "anthropic", "google", "xai"]:
            if name in providers:
                p = providers[name]
                defaults = getattr(config, name)
                setattr(config, name, ProviderConfig(
                    api_key=p.get("api_key", ""),
                    default_model=p.get("default_model", defaults.default_model),
                    base_url=p.get("base_url", ""),
                    **{key: p.get(key, value) for key, value in defaults.llm_settings().items()},
                ))

        agent = data.get("agent", {})
        config.headless = agent.get("headless", False)
        config.max_steps = agent.get("max_steps", 30)
        config.download_dir = agent.get("download_dir", "./downloads")
        config.browser_type = agent.get("browser_type", "chromium")

        ui = data.get("ui", {})
        config.verbose = ui.get("verbose", True)
        config.show_thinking = ui.get("show_thinking", True)

        return config

    def set_api_key(self, provider: str, key: str, use_keyring: bool = True):
        """Set API key for a provider.

        Args:
            provider: Provider name (anthropic, openai, google, ollama, xai)
            key: The API key to store
            use_keyring: If True and keyring is available, stores securely in system keyring.
                        Falls back to config file if keyring is unavailable.
        """
        if provider not in AVAILABLE_MODELS:
            raise InvalidConfigError("provider", provider, "one of: anthropic, openai, google, ollama, xai")

        # Try to store in keyring first for security
        if use_keyring and KEYRING_AVAILABLE:
            try:
                keyring.set_password(KEYRING_SERVICE, f"api_key_{provider}", key)
                # Clear from config file for security
                config = self.load()
                if hasattr(config, provider):
                    getattr(config, provider).api_key = ""  # Clear plaintext
                    self.save()
                return
            except Exception as e:  # Keyring backends raise varied exceptions
                logger.debug("Keyring storage failed for %s, falling back to config file: %s", provider, e)

        # Fallback to config file storage (less secure)
        # P0-SEC: Warn user about plaintext storage
        import warnings
        warnings.warn(
            f"Storing API key for '{provider}' in plaintext config file. "
            "For better security, install 'keyring' package: pip install keyring",
            UserWarning,
            stacklevel=2
        )
        config = self.load()
        if hasattr(config, provider):
            getattr(config, provider).api_key = key
            self.save()

    def set_default_provider(self, provider: str):
        """Set the default provider."""
        config = self.load()
        if provider in AVAILABLE_MODELS:
            config.default_provider = provider
            self.save()
        else:
            raise InvalidConfigError("provider", provider, f"one of: {', '.join(AVAILABLE_MODELS.keys())}")

    def set_default_model(self, provider: str, model: str):
        """Set default model for a provider."""
        config = self.load()
        if hasattr(config, provider):
            getattr(config, provider).default_model = model
            self.save()
        else:
            raise InvalidConfigError("provider", provider, "one of: anthropic, openai, google, ollama, xai")

    def get_current_provider(self) -> str:
        """Get current default provider."""
        return self.load().default_provider

    def get_current_model(self) -> str:
        """Get current default model."""
        config = self.load()
        provider = config.default_provider
        return getattr(config, provider).default_model

    def get_api_key(self, provider: str) -> str:
        """Get API key for provider.

        Checks in order:
        1. Environment variables (highest priority)
        2. System keyring (secure storage)
        3. Config file (plaintext fallback)
        """
        if env_key := _env_api_key(provider):
            return env_key

        if KEYRING_AVAILABLE:
            try:
                key = keyring.get_password(KEYRING_SERVICE, f"api_key_{provider}")
                if key:
                    return key
            except Exception as e:  # Keyring backends raise varied exceptions
                logger.debug("Keyring lookup failed for %s: %s", provider, e)

        config = self.load()
        if hasattr(config, provider):
            return getattr(config, provider).api_key
        return ""

    def has_api_key(self, provider: str) -> bool:
        """Check if provider has API key configured."""
        return bool(self.get_api_key(provider))

    def delete_api_key(self, provider: str):
        """Delete API key for a provider from all storage locations.

        Removes from both keyring and config file for security.
        """
        if provider not in AVAILABLE_MODELS:
            raise InvalidConfigError("provider", provider, "one of: anthropic, openai, google, ollama, xai")

        # Remove from keyring
        if KEYRING_AVAILABLE:
            try:
                keyring.delete_password(KEYRING_SERVICE, f"api_key_{provider}")
            except Exception as e:  # Keyring backends raise varied exceptions
                logger.debug("Keyring delete failed for %s: %s", provider, e)

        # Remove from config file
        config = self.load()
        if hasattr(config, provider):
            getattr(config, provider).api_key = ""
            self.save()

    def is_keyring_available(self) -> bool:
        """Check if system keyring is available for secure storage."""
        return KEYRING_AVAILABLE


# =============================================================================
# Configuration Validation
# =============================================================================

@dataclass
class ValidationResult:
    """Result of configuration validation."""
    valid: bool
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    def add_error(self, message: str) -> None:
        """Add a validation error."""
        self.errors.append(message)
        self.valid = False

    def add_warning(self, message: str) -> None:
        """Add a validation warning."""
        self.warnings.append(message)

    def __bool__(self) -> bool:
        """Return True if validation passed."""
        return self.valid


class ConfigValidator:
    """
    Validates Blackreach configuration.

    Checks:
    - Required fields are present
    - Values are within valid ranges
    - API keys have correct format
    - Paths are valid
    - Provider/model combinations are valid
    """

    # API key patterns for basic format validation
    API_KEY_PATTERNS = {
        "openai": re.compile(r"^sk-[a-zA-Z0-9_-]{20,}$"),
        "anthropic": re.compile(r"^sk-ant-[a-zA-Z0-9_-]{20,}$"),
        "google": re.compile(r"^AIza[a-zA-Z0-9_-]{30,}$"),
        "xai": re.compile(r"^xai-[a-zA-Z0-9_-]{20,}$"),
    }

    # Valid ranges for numeric settings
    VALID_RANGES = {
        "max_steps": (1, 1000),
        "timeout": (1, 600),
    }

    def __init__(self):
        pass

    def validate(self, config: Config) -> ValidationResult:
        """
        Perform full configuration validation.

        Args:
            config: Config object to validate

        Returns:
            ValidationResult with errors and warnings
        """
        result = ValidationResult(valid=True)

        # Validate provider
        self._validate_provider(config, result)

        # Validate agent settings
        self._validate_agent_settings(config, result)

        # Validate paths
        self._validate_paths(config, result)

        # Validate API keys for active provider
        self._validate_api_keys(config, result)

        # Validate model selection
        self._validate_model(config, result)

        provider_config = getattr(config, config.default_provider, None)
        if provider_config:
            from types import SimpleNamespace
            settings = SimpleNamespace(provider=config.default_provider, **provider_config.llm_settings())
            for error in settings_errors(settings):
                result.add_error(error)

        return result

    def _validate_provider(self, config: Config, result: ValidationResult) -> None:
        """Validate provider configuration."""
        if not config.default_provider:
            result.add_error("default_provider is required")
            return

        if config.default_provider not in AVAILABLE_MODELS:
            result.add_error(
                f"Invalid provider '{config.default_provider}'. "
                f"Valid options: {', '.join(AVAILABLE_MODELS.keys())}"
            )

    def _validate_agent_settings(self, config: Config, result: ValidationResult) -> None:
        """Validate agent-related settings."""
        # max_steps
        min_steps, max_steps = self.VALID_RANGES["max_steps"]
        if not (min_steps <= config.max_steps <= max_steps):
            result.add_error(
                f"max_steps must be between {min_steps} and {max_steps}, "
                f"got {config.max_steps}"
            )

        # browser_type
        valid_browsers = ["chromium", "firefox", "webkit"]
        if config.browser_type not in valid_browsers:
            result.add_error(
                f"Invalid browser_type '{config.browser_type}'. "
                f"Valid options: {', '.join(valid_browsers)}"
            )

        # headless (must be bool)
        if not isinstance(config.headless, bool):
            result.add_warning(
                f"headless should be boolean, got {type(config.headless).__name__}"
            )

    def _validate_paths(self, config: Config, result: ValidationResult) -> None:
        """Validate path configurations."""
        download_dir = Path(config.download_dir)

        # Check if download_dir is absolute or relative
        if not download_dir.is_absolute():
            # Relative paths are allowed but warn
            result.add_warning(
                f"download_dir '{config.download_dir}' is relative. "
                "Consider using an absolute path for clarity."
            )

        # Try to create download directory if it doesn't exist
        try:
            download_dir.mkdir(parents=True, exist_ok=True)
        except PermissionError:
            result.add_error(
                f"Cannot create download directory '{config.download_dir}': Permission denied"
            )
        except OSError as e:
            result.add_error(
                f"Cannot create download directory '{config.download_dir}': {e}"
            )

    def _validate_api_keys(self, config: Config, result: ValidationResult) -> None:
        """Validate API keys for cloud providers."""
        provider = config.default_provider

        # Ollama doesn't need an API key
        if provider == "ollama":
            return

        provider_config = getattr(config, provider, None)
        if not provider_config:
            result.add_error(f"Missing configuration for provider '{provider}'")
            return

        api_key = _env_api_key(provider) or provider_config.api_key

        # Check if API key is set
        if not api_key:
            result.add_error(
                f"API key required for provider '{provider}'. "
                f"Set it with 'blackreach config' or environment variable."
            )
            return

        # Check API key format (basic validation)
        pattern = self.API_KEY_PATTERNS.get(provider)
        if pattern and not pattern.match(api_key):
            result.add_warning(
                f"API key for '{provider}' doesn't match expected format. "
                "It may still be valid, but please verify."
            )

    def _validate_model(self, config: Config, result: ValidationResult) -> None:
        """Validate model selection."""
        provider = config.default_provider
        if provider not in AVAILABLE_MODELS:
            return  # Already reported in provider validation

        provider_config = getattr(config, provider, None)
        if not provider_config:
            return

        model = provider_config.default_model
        if not model:
            result.add_warning(
                f"No default model set for '{provider}'. "
                f"Available models: {', '.join(AVAILABLE_MODELS[provider][:3])}..."
            )
            return

        # Check if model is in known models (warning only, could be custom)
        known_models = AVAILABLE_MODELS.get(provider, [])
        if model not in known_models:
            result.add_warning(
                f"Model '{model}' not in known models for '{provider}'. "
                f"It may be a custom model or a typo."
            )

    def validate_for_run(self, config: Config, provider: str = None, model: str = None) -> ValidationResult:
        """
        Validate configuration for an actual agent run.

        This is stricter than general validation - ensures everything
        needed for a run is properly configured.

        Args:
            config: Config object
            provider: Override provider to use
            model: Override model to use

        Returns:
            ValidationResult
        """
        result = ValidationResult(valid=True)

        use_provider = provider or config.default_provider
        provider_config = getattr(config, use_provider, None)
        use_model = model or (provider_config.default_model if provider_config else None)

        # Must have a valid provider
        if use_provider not in AVAILABLE_MODELS:
            result.add_error(f"Invalid provider: {use_provider}")
            return result

        # Must have API key for cloud providers
        if use_provider != "ollama":
            if not provider_config or not (_env_api_key(use_provider) or provider_config.api_key):
                result.add_error(
                    f"No API key configured for {use_provider}. "
                    f"Run 'blackreach config' to set it up."
                )

        # Must have a model
        if not use_model:
            result.add_error(
                f"No model specified for {use_provider}. "
                f"Run 'blackreach config' to set a default model."
            )

        if provider_config:
            from types import SimpleNamespace
            settings = SimpleNamespace(provider=use_provider, **provider_config.llm_settings())
            for error in settings_errors(settings):
                result.add_error(error)

        # Validate max_steps
        if config.max_steps < 1:
            result.add_error("max_steps must be at least 1")

        return result


def validate_config(config: Config = None) -> ValidationResult:
    """
    Convenience function to validate configuration.

    Args:
        config: Config to validate, or None to load and validate current config

    Returns:
        ValidationResult with errors and warnings
    """
    if config is None:
        config = config_manager.load()

    validator = ConfigValidator()
    return validator.validate(config)


def validate_for_run(provider: str = None, model: str = None) -> ValidationResult:
    """
    Validate configuration is ready for an agent run.

    Args:
        provider: Override provider
        model: Override model

    Returns:
        ValidationResult
    """
    config = config_manager.load()
    validator = ConfigValidator()
    return validator.validate_for_run(config, provider, model)


# Global config manager instance
config_manager = ConfigManager()
