"""
New Parameter System for Backtrader

This module implements a modern parameter system that replaces the metaclass-based
parameter handling with descriptor-based approach. This provides better type safety,
validation, and maintainability while maintaining backward compatibility.

Key Components:
- ParameterDescriptor: Core descriptor for parameter handling
- ParameterManager: Parameter storage and management
- ParameterizedBase: Base class for parameterized objects (without metaclass)
- Type checking and validation mechanisms
- Python 3.6+ __set_name__ support
"""

import copy
import time as _time
from collections import OrderedDict
from typing import Any, Callable, Dict, List, Optional, Set, Tuple, Type, Union, cast

from .utils.log_message import get_logger
from .utils.py3 import string_types

logger = get_logger(__name__)

_PARAMETER_ACCESSOR_DIRECT_ATTRS = frozenset(
    {
        "get",
        "isdefault",
        "items",
        "keys",
        "notdefault",
        "params",
        "to_dict",
        "values",
    }
)


def _clone_parameter_default(value):
    """Copy built-in containers, keeping arbitrary injected objects by identity.

    Resources such as locks and ports are often deliberately shared defaults and
    need not support copying.  Memoizing those leaves also permits cycles and
    aliases between the built-in containers to be preserved by ``deepcopy``.
    """
    if type(value) not in (dict, list, tuple, set, frozenset):
        return value

    memo = {}
    visited = set()

    def preserve_leaves(item):
        ident = id(item)
        if ident in visited:
            return
        visited.add(ident)
        if type(item) is dict:
            for key, child in item.items():
                preserve_leaves(key)
                preserve_leaves(child)
        elif type(item) in (list, tuple, set, frozenset):
            for child in item:
                preserve_leaves(child)
        else:
            memo[ident] = item

    preserve_leaves(value)
    return copy.deepcopy(value, memo)


class ParameterDescriptor:
    """
    Advanced parameter descriptor with type checking and validation.

    This descriptor replaces the metaclass-based parameter system with a more
    modern and maintainable approach. It provides:

    - Automatic type checking and conversion
    - Value validation
    - Default value handling
    - Documentation support
    - Python 3.6+ __set_name__ support
    """

    def __init__(
        self,
        default: Any = None,
        type_: Optional[Union[Type, Tuple[Type, ...]]] = None,
        validator: Optional[Callable[[Any], bool]] = None,
        doc: Optional[str] = None,
        name: Optional[str] = None,
        required: bool = False,
    ):
        """
        Initialize parameter descriptor.

        Args:
            default: Default value for the parameter
            type_: Expected type for the parameter (enables type checking)
            validator: Function to validate parameter values
            doc: Documentation string for the parameter
            name: Parameter name (usually set by __set_name__)
            required: Reject None; a valid non-None default satisfies the requirement
        """
        self.default = default
        self.type_ = type_
        self.validator = validator
        self.doc = doc
        self.name: Optional[str] = name
        self.required = required

        # Internal attribute name where the value is stored. Always set to a
        # concrete string by __set_name__ before the descriptor is ever used.
        self._attr_name: Optional[str] = None

    def __set_name__(self, owner, name):
        """
        Called when the descriptor is assigned to a class attribute.
        This is a Python 3.6+ feature that automatically sets the parameter name.
        """
        self.name = name
        self._attr_name = f"_param_{name}"

        # Don't register with owner._parameter_descriptors here since we use lazy loading
        # The _compute_parameter_descriptors method will find this descriptor later

    def __get__(self, obj, objtype=None):
        """Get parameter value from object instance."""
        if obj is None:
            return self

        # Get value from parameter manager
        if hasattr(obj, "_param_manager"):
            return obj._param_manager.get(self.name, self.default)

        # Fallback: get from object attribute. _attr_name is a str post __set_name__.
        return getattr(obj, self._attr_name, self.default)

    def __set__(self, obj, value):
        """Set parameter value on object instance with validation."""
        # Set value through parameter manager
        if hasattr(obj, "_param_manager"):
            obj._param_manager.set(self.name, value)
        else:
            # Fallback: set as object attribute (_attr_name is str post __set_name__).
            setattr(obj, self._attr_name, self.normalize(value))

    def normalize(self, value):
        """Convert and validate a value consistently for every write path."""
        if self.required and value is None:
            raise ValueError(f"Parameter '{self.name}' is required")
        if self.type_ is not None and value is not None:
            if not isinstance(value, self.type_):
                # Only a single concrete type can be used to coerce the value;
                # a tuple of types (used for isinstance checks like
                # (list, type(None))) is not callable, so skip conversion.
                if isinstance(self.type_, tuple):
                    type_names = ", ".join(getattr(t, "__name__", str(t)) for t in self.type_)
                    raise TypeError(
                        f"Parameter '{self.name}' expects one of ({type_names}), "
                        f"got {type(value).__name__}."
                    )
                try:
                    if self.type_ is bool:
                        if value in (0, "False", "false"):
                            value = False
                        elif value in (1, "True", "true"):
                            value = True
                        else:
                            raise ValueError("expected True, False, 1 or 0")
                    else:
                        value = self.type_(value)
                except (ValueError, TypeError) as e:
                    logger.error("parameters:125 re-raising ValueError,TypeError", exc_info=True)
                    raise TypeError(
                        f"Parameter '{self.name}' expects {self.type_.__name__}, "
                        f"got {type(value).__name__}. Conversion failed: {e}"
                    ) from e

        # Value validation
        if self.validator is not None:
            if not self.validator(value):
                raise ValueError(f"Invalid value for parameter '{self.name}': {value}")

        return value

    def __delete__(self, obj):
        """Delete parameter value, reverting to default."""
        if hasattr(obj, "_param_manager"):
            obj._param_manager.reset(self.name)
        elif hasattr(obj, self._attr_name):
            delattr(obj, self._attr_name)

    def validate(self, value: Any) -> bool:
        """
        Validate a value for this parameter.

        Args:
            value: Value to validate

        Returns:
            True if value is valid, False otherwise
        """
        try:
            self.normalize(value)
            return True
        except (ValueError, TypeError):
            return False

    def get_type_info(self) -> Dict[str, Any]:
        """Get type information for this parameter."""
        return {
            "name": self.name,
            "type": self.type_,
            "default": self.default,
            "required": self.required,
            "has_validator": self.validator is not None,
            "doc": self.doc,
        }


class ParameterManager:
    """
    Enhanced Parameter storage and management system.

    This class manages parameter values for an object, replacing the functionality
    of AutoInfoClass. It provides efficient storage, inheritance support, batch
    operations, and advanced features like change tracking, callbacks, and
    transactional updates.

    New Features in Day 32-33:
    - Parameter change history and tracking
    - Change callbacks and notifications
    - Parameter locking mechanism
    - Parameter groups for organization
    - Advanced inheritance with conflict resolution
    - Lazy default value evaluation
    - Transactional batch updates
    """

    def __init__(
        self,
        descriptors: Dict[str, ParameterDescriptor],
        initial_values: Optional[Dict[str, Any]] = None,
        enable_history: bool = True,
        enable_callbacks: bool = True,
    ):
        """
        Initialize parameter manager.

        Args:
            descriptors: Dictionary of parameter descriptors
            initial_values: Initial parameter values
            enable_history: Whether to track parameter change history
            enable_callbacks: Whether to enable change callbacks
        """
        self._descriptors = descriptors.copy()
        self._values: Dict[str, Any] = {}
        self._defaults: Dict[str, Any] = {}
        self._modified: Set[str] = set()

        # Extract defaults from descriptors
        for name, desc in descriptors.items():
            self._defaults[name] = desc.default

        # Advanced features
        self._enable_history = enable_history
        self._enable_callbacks = enable_callbacks

        # Change tracking
        self._change_history: Optional[Dict[str, Any]] = {} if enable_history else None
        self._history_seq = 0  # Sequence counter for history ordering
        self._change_callbacks: Optional[Dict[str, Any]] = {} if enable_callbacks else None
        self._global_callbacks: Optional[List[Callable]] = [] if enable_callbacks else None

        # Parameter locking
        self._locked_params: Set[str] = set()

        # Parameter groups
        self._param_groups: Dict[str, List[str]] = {}
        self._param_to_group: Dict[str, str] = {}

        # Lazy defaults
        self._lazy_defaults: Dict[str, Callable[[], Any]] = {}

        # Dependencies
        self._dependencies: Dict[str, List[str]] = {}  # param -> list of dependents
        self._dependents: Dict[str, List[str]] = {}  # dependent -> list of params it depends on

        # Transaction support
        self._in_transaction = False
        self._transaction_snapshot = None

        # Value cache for lazy evaluation
        self._value_cache: Dict[str, Any] = {}
        self._cache_valid: Set[str] = set()

        # Inheritance tracking
        self._inheritance_sources: Dict[str, Any] = {}  # param -> source ParameterManager

        # Set initial values
        if initial_values:
            self.update(initial_values, validate_all=False)

    def _invalidate_cache(self, name: str) -> None:
        """Invalidate cache for a parameter."""
        self._cache_valid.discard(name)
        self._value_cache.pop(name, None)

    def _clear_cache(self) -> None:
        """Clear all cached values."""
        self._value_cache.clear()
        self._cache_valid.clear()

    # Sentinel object for detecting missing keys (faster than 'in' check)
    _MISSING = object()

    def get(self, name: str, default: Any = None, _MISSING=_MISSING) -> Any:
        """
        Get parameter value with optimized caching and lazy evaluation support.

        Args:
            name: Parameter name
            default: Default value if parameter not found

        Returns:
            Parameter value
        """
        # PERFORMANCE OPTIMIZATION: _MISSING as default arg avoids class attribute lookup
        # Fast path: Check if we have a custom value (most common case)
        val = self._values.get(name, _MISSING)
        if val is not _MISSING:
            return val

        # Fast path: Check if we have a cached descriptor default
        val = self._value_cache.get(name, _MISSING)
        if val is not _MISSING:
            return val

        # Check lazy defaults
        lazy_func = self._lazy_defaults.get(name, _MISSING)
        if lazy_func is not _MISSING:
            if name not in self._cache_valid:
                try:
                    computed_value = lazy_func()
                    self._value_cache[name] = computed_value
                    self._cache_valid.add(name)
                    return computed_value
                except Exception:
                    # If lazy evaluation fails, use descriptor default
                    logger.debug("parameters:352 fallback on Exception")
                    desc = self._descriptors.get(name, _MISSING)
                    if desc is not _MISSING:
                        default_val = self._get_descriptor_default(desc)
                        self._value_cache[name] = default_val
                        return default_val
                    return default
            return self._value_cache[name]

        # Cache descriptor default for faster subsequent access
        desc = self._descriptors.get(name, _MISSING)
        if desc is not _MISSING:
            default_val = self._get_descriptor_default(desc)
            self._value_cache[name] = default_val
            return default_val

        # Use provided default
        return default

    @staticmethod
    def _get_descriptor_default(desc):
        value = _clone_parameter_default(desc.default)
        try:
            return desc.normalize(value)
        except (ValueError, TypeError):
            # Required fields may be filled by an initial override. Instance
            # initialization checks any defaults which remain in effect.
            return value

    def set(
        self,
        name: str,
        value: Any,
        force: bool = False,
        trigger_callbacks: bool = True,
        skip_validation: bool = False,
    ) -> None:
        """
        Set parameter value with validation and dependency updates.

        Args:
            name: Parameter name
            value: Parameter value
            force: Force setting even if parameter is locked
            trigger_callbacks: Whether to trigger change callbacks
            skip_validation: Skip validation (use with caution)
        """
        # Check if parameter is locked
        if not force and name in self._locked_params:
            raise ValueError(f"Parameter '{name}' is locked and cannot be modified")

        # Get old value for callbacks and history
        old_value = self.get(name)

        # Validate if not skipping validation
        descriptor = self._descriptors.get(name) if not skip_validation else None
        if descriptor is not None:
            value = descriptor.normalize(value)

        # Set the value
        self._values[name] = value
        self._modified.add(name)

        # Invalidate cache
        self._invalidate_cache(name)

        # Record change in history
        if self._enable_history and self._change_history is not None:
            self._history_seq += 1
            self._change_history.setdefault(name, []).append(
                {
                    "timestamp": _time.time(),
                    "seq": self._history_seq,
                    "old_value": old_value,
                    "new_value": value,
                    "forced": force,
                }
            )

        # Trigger callbacks only if not in transaction
        has_callbacks = bool(self._global_callbacks) or (
            self._change_callbacks is not None and name in self._change_callbacks
        )
        if (
            trigger_callbacks
            and self._enable_callbacks
            and not self._in_transaction
            and has_callbacks
        ):
            self._trigger_change_callbacks(name, old_value, value)

        # Update dependent parameters
        self._update_dependents(name, value)

    def reset(self, name: str, force: bool = False) -> None:
        """
        Reset parameter to its default value.

        Args:
            name: Parameter name
            force: Force reset even if parameter is locked
        """
        # Check if parameter is locked
        if not force and name in self._locked_params:
            raise ValueError(f"Parameter '{name}' is locked and cannot be reset")

        # Get old value for callbacks
        old_value = self.get(name)

        # Remove from values (will revert to default)
        if name in self._values:
            del self._values[name]

        # Remove from modified set
        self._modified.discard(name)

        # Invalidate cache
        self._invalidate_cache(name)

        # Get new value (should be default)
        new_value = self.get(name)

        # Record change in history
        if self._enable_history and self._change_history is not None:
            self._history_seq += 1
            self._change_history.setdefault(name, []).append(
                {
                    "timestamp": _time.time(),
                    "seq": self._history_seq,
                    "old_value": old_value,
                    "new_value": new_value,
                    "reset": True,
                    "forced": force,
                }
            )

        # Trigger callbacks only if not in transaction
        has_callbacks = bool(self._global_callbacks) or (
            self._change_callbacks is not None and name in self._change_callbacks
        )
        if self._enable_callbacks and not self._in_transaction and has_callbacks:
            self._trigger_change_callbacks(name, old_value, new_value)

        # Update dependent parameters
        self._update_dependents(name, new_value)

    def update(
        self,
        values: Union[Dict[str, Any], "ParameterManager"],
        force: bool = False,
        validate_all: bool = True,
    ) -> None:
        """
        Update multiple parameters at once.

        Args:
            values: Dictionary of parameter values or another ParameterManager
            force: Force update even for locked parameters
            validate_all: Validate all parameters before updating any
        """
        if isinstance(values, ParameterManager):
            values = values.to_dict()

        # Validate and normalize all parameters first if requested.
        if validate_all:
            validation_errors = []
            normalized_values = {}

            # Check for locked parameters
            for name, value in values.items():
                if not force and name in self._locked_params:
                    validation_errors.append(f"Parameter '{name}' is locked")

            # Check parameter validation
            for name, value in values.items():
                if name in self._descriptors:
                    descriptor = self._descriptors[name]
                    try:
                        normalized_values[name] = descriptor.normalize(value)
                    except (ValueError, TypeError):
                        validation_errors.append(f"Invalid value for '{name}': {value}")
                else:
                    normalized_values[name] = value

            if validation_errors:
                raise ValueError("Validation errors: " + "; ".join(validation_errors))
            values = normalized_values

        # Update parameters
        for name, value in values.items():
            self.set(name, value, force=force, skip_validation=validate_all)

    def to_dict(self) -> Dict[str, Any]:
        """
        Convert parameter manager to dictionary.

        Returns:
            Dictionary of current parameter values
        """
        result = {}
        for name in self._descriptors:
            result[name] = self.get(name)
        return result

    def keys(self):
        """Get parameter names."""
        return self._descriptors.keys()

    def items(self):
        """Get parameter name-value pairs."""
        for name in self._descriptors:
            yield name, self.get(name)

    def values(self):
        """Get parameter values."""
        for name in self._descriptors:
            yield self.get(name)

    def __getitem__(self, name):
        return self.get(name)

    def __setitem__(self, name, value):
        self.set(name, value)

    def __contains__(self, name):
        return name in self._descriptors

    def __len__(self):
        return len(self._descriptors)

    def __iter__(self):
        return iter(self._descriptors)

    def copy(self) -> "ParameterManager":
        """
        Create a copy of this parameter manager.

        Returns:
            New ParameterManager instance with same values
        """
        new_manager = ParameterManager(
            self._descriptors,
            enable_history=self._enable_history,
            enable_callbacks=self._enable_callbacks,
        )

        # Copy current values
        new_manager._values = self._values.copy()
        new_manager._modified = self._modified.copy()

        # Copy advanced features
        if self._enable_history and self._change_history:
            new_manager._change_history = {k: v.copy() for k, v in self._change_history.items()}

        new_manager._locked_params = self._locked_params.copy()
        new_manager._param_groups = self._param_groups.copy()
        new_manager._param_to_group = self._param_to_group.copy()
        new_manager._lazy_defaults = self._lazy_defaults.copy()
        new_manager._dependencies = {k: v.copy() for k, v in self._dependencies.items()}
        new_manager._dependents = {k: v.copy() for k, v in self._dependents.items()}

        return new_manager

    def inherit_from(
        self,
        parent: "ParameterManager",
        strategy: str = "merge",
        conflict_resolution: str = "parent",
        selective: Optional[List[str]] = None,
    ) -> None:
        """
        Inherit parameters from another ParameterManager.

        Args:
            parent: Parent ParameterManager to inherit from
            strategy: Inheritance strategy ('merge', 'replace', 'add_only', 'selective')
            conflict_resolution: How to resolve conflicts ('parent', 'child', 'error', 'raise')
            selective: Only inherit specific parameters (list of names)
        """
        if strategy == "replace":
            self._inherit_replace(parent, selective)
        elif strategy == "merge":
            self._inherit_merge(parent, conflict_resolution, selective)
        elif strategy == "add_only":
            self._inherit_add_only(parent, selective)
        elif strategy == "selective":
            self._inherit_selective(parent, conflict_resolution, selective)
        else:
            raise ValueError(f"Unknown inheritance strategy: {strategy}")

    def _copy_param_from(self, parent: "ParameterManager", name: str) -> None:
        """Copy a single parameter's descriptor/default/current value from parent."""
        self._descriptors[name] = parent._descriptors[name]
        self._defaults[name] = parent._defaults[name]
        self._values[name] = parent.get(name)
        self._inheritance_sources[name] = parent

    def _parent_has_set(self, parent: "ParameterManager", name: str) -> bool:
        """Whether the parent has a non-default (explicitly set) value for name."""
        return parent.get(name) != parent._defaults.get(name) or name in parent._values

    def _resolve_conflict(self, parent: "ParameterManager", name: str, conflict_resolution: str):
        """Apply conflict_resolution for a parameter present in both managers."""
        if conflict_resolution == "parent":
            self._copy_param_from(parent, name)
        elif conflict_resolution == "child":
            # Keep current values
            pass
        elif conflict_resolution in ("error", "raise"):
            raise ValueError(f"Parameter '{name}' conflicts between parent and child")

    def _inherit_replace(self, parent: "ParameterManager", selective: Optional[List[str]]) -> None:
        """Replace strategy: overwrite (selected) params with the parent's."""
        names = selective if selective else list(parent._descriptors)
        for name in names:
            if name in parent._descriptors:
                self._copy_param_from(parent, name)

    def _inherit_merge(
        self,
        parent: "ParameterManager",
        conflict_resolution: str,
        selective: Optional[List[str]],
    ) -> None:
        """Merge strategy: only touch params present in both, honoring conflicts."""
        params_to_process = selective if selective else parent._descriptors.keys()
        for name in params_to_process:
            if name in parent._descriptors and name in self._descriptors:
                parent_has_value = self._parent_has_set(parent, name)
                child_has_value = self.get(name) != self._defaults.get(name) or name in self._values
                if parent_has_value and child_has_value:
                    self._resolve_conflict(parent, name, conflict_resolution)
                elif parent_has_value and not child_has_value:
                    # Parent has value, child has default - inherit from parent
                    self._copy_param_from(parent, name)
                # If only child has value, keep child's value

    def _inherit_add_only(self, parent: "ParameterManager", selective: Optional[List[str]]) -> None:
        """Add-only strategy: copy params that don't already exist on the child."""
        params_to_process = selective if selective else parent._descriptors.keys()
        for name in params_to_process:
            if name in parent._descriptors and name not in self._descriptors:
                self._copy_param_from(parent, name)

    def _inherit_selective(
        self,
        parent: "ParameterManager",
        conflict_resolution: str,
        selective: Optional[List[str]],
    ) -> None:
        """Selective strategy: like merge, but driven by an explicit name list."""
        if not selective:
            raise ValueError("Selective strategy requires a list of parameter names")
        for name in selective:
            if name in parent._descriptors:
                if name in self._descriptors:
                    self._resolve_conflict(parent, name, conflict_resolution)
                else:
                    # No conflict, add parameter
                    self._copy_param_from(parent, name)

    def get_inheritance_info(self, name: str) -> Optional[Dict[str, Any]]:
        """
        Get inheritance information for a parameter.

        Args:
            name: Parameter name

        Returns:
            Dictionary with inheritance information, or None if not available
        """
        if name not in self._descriptors:
            return None

        descriptor = self._descriptors[name]

        # Check if parameter is inherited (not in _modified set and has different value than default)
        current_value = self.get(name)
        is_inherited = (
            name not in self._modified
            and current_value != descriptor.default
            and name in self._values
        )

        return {
            "name": name,
            "current_value": current_value,
            "default_value": descriptor.default,
            "is_modified": name in self._modified,
            "type": descriptor.type_,
            "has_validator": descriptor.validator is not None,
            "doc": descriptor.doc,
            "is_locked": name in self._locked_params,
            "group": self._param_to_group.get(name),
            "has_lazy_default": name in self._lazy_defaults,
            "dependents": self._dependencies.get(name, []),
            "depends_on": self._dependents.get(name, []),
            "inherited": is_inherited,
            "source": self._inheritance_sources.get(name),
        }

    # Parameter locking methods
    def lock_parameter(self, name: str) -> None:
        """Lock a parameter to prevent modification."""
        if name in self._descriptors:
            self._locked_params.add(name)
        else:
            raise ValueError(f"Parameter '{name}' does not exist")

    def unlock_parameter(self, name: str) -> None:
        """Unlock a parameter to allow modification."""
        self._locked_params.discard(name)

    def is_locked(self, name: str) -> bool:
        """Check if a parameter is locked."""
        return name in self._locked_params

    def get_locked_parameters(self) -> List[str]:
        """Get list of locked parameter names."""
        return list(self._locked_params)

    # Parameter grouping methods
    def create_group(self, group_name: str, param_names: List[str]) -> None:
        """
        Create a parameter group.

        Args:
            group_name: Name of the group
            param_names: List of parameter names to include in the group
        """
        # Validate that all parameters exist
        invalid_params = [name for name in param_names if name not in self._descriptors]
        if invalid_params:
            raise AttributeError(f"Invalid parameters for group '{group_name}': {invalid_params}")

        self._param_groups[group_name] = param_names.copy()

        # Update reverse mapping
        for param_name in param_names:
            self._param_to_group[param_name] = group_name

    def get_group(self, group_name: str) -> List[str]:
        """Get parameter names in a group."""
        return self._param_groups.get(group_name, []).copy()

    def get_parameter_group(self, param_name: str) -> Optional[str]:
        """Get the group name for a parameter."""
        return self._param_to_group.get(param_name)

    def set_group(self, group_name: str, values: Dict[str, Any]) -> None:
        """Set values for all parameters in a group."""
        if group_name not in self._param_groups:
            raise ValueError(f"Group '{group_name}' does not exist")

        group_params = self._param_groups[group_name]
        filtered_values = {k: v for k, v in values.items() if k in group_params}
        self.update(filtered_values)

    def get_group_values(self, group_name: str) -> Dict[str, Any]:
        """Get values for all parameters in a group."""
        if group_name not in self._param_groups:
            raise ValueError(f"Group '{group_name}' does not exist")

        group_params = self._param_groups[group_name]
        return {name: self.get(name) for name in group_params}

    # Lazy defaults
    def set_lazy_default(self, name: str, lazy_func: Callable[[], Any]) -> None:
        """
        Set a lazy default function for a parameter.

        Args:
            name: Parameter name
            lazy_func: Function that returns the default value when called
        """
        if name not in self._descriptors:
            raise ValueError(f"Parameter '{name}' does not exist")

        self._lazy_defaults[name] = lazy_func
        self._invalidate_cache(name)

    def clear_lazy_default(self, name: str) -> None:
        """Clear lazy default for a parameter."""
        if name in self._lazy_defaults:
            del self._lazy_defaults[name]
            self._invalidate_cache(name)

    # Change callbacks
    def add_change_callback(
        self, callback: Callable[[str, Any, Any], None], param_name: Optional[str] = None
    ) -> None:
        """
        Add a callback function that will be called when parameters change.

        Args:
            callback: Function to call with (param_name, old_value, new_value)
            param_name: Specific parameter to watch, or None for all parameters
        """
        if not self._enable_callbacks:
            return

        if param_name is None:
            # Global callback
            if self._global_callbacks is not None:
                self._global_callbacks.append(callback)
        else:
            # Parameter-specific callback
            if self._change_callbacks is not None:
                if param_name not in self._change_callbacks:
                    self._change_callbacks[param_name] = []
                self._change_callbacks[param_name].append(callback)

    def remove_change_callback(
        self, callback: Callable[[str, Any, Any], None], param_name: Optional[str] = None
    ) -> None:
        """Remove a change callback."""
        if not self._enable_callbacks:
            return

        if param_name is None:
            # Remove from global callbacks
            if self._global_callbacks is not None and callback in self._global_callbacks:
                self._global_callbacks.remove(callback)
        else:
            # Remove from parameter-specific callbacks
            if (
                self._change_callbacks is not None
                and param_name in self._change_callbacks
                and callback in self._change_callbacks[param_name]
            ):
                self._change_callbacks[param_name].remove(callback)

    def _trigger_change_callbacks(self, name: str, old_value: Any, new_value: Any) -> None:
        """Trigger change callbacks for a parameter."""
        if not self._enable_callbacks:
            return

        # Trigger parameter-specific callbacks
        if self._change_callbacks is not None and name in self._change_callbacks:
            for callback in self._change_callbacks[name]:
                try:
                    callback(name, old_value, new_value)
                except Exception as e:
                    logger.debug("Parameter change callback failed for '%s': %s", name, e)

        # Trigger global callbacks
        if self._global_callbacks is not None:
            for callback in self._global_callbacks:
                try:
                    callback(name, old_value, new_value)
                except Exception as e:
                    logger.debug("Global parameter callback failed for '%s': %s", name, e)

    # History methods
    def get_change_history(self, name: str, limit: Optional[int] = None) -> List[tuple]:
        """
        Get change history for a parameter.

        Args:
            name: Parameter name
            limit: Maximum number of history entries to return

        Returns:
            List of history entries (newest first) in format (old_value, new_value, timestamp)
        """
        if not self._enable_history or self._change_history is None:
            return []

        history = self._change_history.get(name, [])

        # Sort by sequence number (newest first) for reliable ordering
        sorted_history = sorted(history, key=lambda x: x.get("seq", 0), reverse=True)

        if limit is not None:
            sorted_history = sorted_history[:limit]

        # Convert to tuple format (old_value, new_value, timestamp)
        return [
            (entry["old_value"], entry["new_value"], entry["timestamp"]) for entry in sorted_history
        ]

    def clear_history(self, name: Optional[str] = None) -> None:
        """
        Clear change history.

        Args:
            name: Specific parameter name, or None to clear all history
        """
        if not self._enable_history or self._change_history is None:
            return

        if name is None:
            self._change_history.clear()
        elif name in self._change_history:
            del self._change_history[name]

    # Dependency management
    def add_dependency(self, param_name: str, dependent_param: str) -> None:
        """
        Add a dependency relationship between parameters.

        Args:
            param_name: Parameter that others depend on
            dependent_param: Parameter that depends on param_name
        """
        # Validate parameters exist
        if param_name not in self._descriptors:
            raise AttributeError(f"Parameter '{param_name}' does not exist")
        if dependent_param not in self._descriptors:
            raise AttributeError(f"Dependent parameter '{dependent_param}' does not exist")

        # Add to dependencies
        if param_name not in self._dependencies:
            self._dependencies[param_name] = []
        if dependent_param not in self._dependencies[param_name]:
            self._dependencies[param_name].append(dependent_param)

        # Add to dependents (reverse mapping)
        if dependent_param not in self._dependents:
            self._dependents[dependent_param] = []
        if param_name not in self._dependents[dependent_param]:
            self._dependents[dependent_param].append(param_name)

    def remove_dependency(self, param_name: str, dependent_param: str) -> None:
        """Remove a dependency relationship."""
        if param_name in self._dependencies:
            if dependent_param in self._dependencies[param_name]:
                self._dependencies[param_name].remove(dependent_param)

        if dependent_param in self._dependents:
            if param_name in self._dependents[dependent_param]:
                self._dependents[dependent_param].remove(param_name)

    def get_dependencies(self, param_name: str) -> List[str]:
        """Get list of parameters that depend on the given parameter."""
        return self._dependencies.get(param_name, []).copy()

    def get_dependents(self, param_name: str) -> List[str]:
        """Get list of parameters that this parameter depends on."""
        return self._dependents.get(param_name, []).copy()

    def _update_dependents(self, param_name: str, new_value: Any) -> None:
        """Update dependent parameters when a parameter changes."""
        for dependent in self._dependencies.get(param_name, ()):
            # This is a placeholder for custom dependency logic
            # In a real implementation, you might have specific update rules
            pass

    # Transaction support
    def begin_transaction(self) -> None:
        """Begin a parameter transaction."""
        if self._in_transaction:
            raise RuntimeError("Already in a transaction")

        self._in_transaction = True
        self._transaction_snapshot = {
            "values": self._values.copy(),
            "modified": self._modified.copy(),
        }

    def commit_transaction(self) -> None:
        """Commit the current transaction."""
        if not self._in_transaction:
            raise RuntimeError("Not in a transaction")

        # Collect changes made during transaction for callbacks
        if self._enable_callbacks and self._transaction_snapshot:
            old_values = self._transaction_snapshot["values"]
            affected_names = set(old_values) | set(self._values)
            for name in affected_names:
                old_value = old_values.get(name, self._defaults.get(name))
                new_value = self.get(name)
                if new_value != old_value:
                    self._trigger_change_callbacks(name, old_value, new_value)

        # Transaction is committed by keeping current state
        self._in_transaction = False
        self._transaction_snapshot = None

    def rollback_transaction(self) -> None:
        """Rollback the current transaction."""
        if not self._in_transaction:
            raise RuntimeError("Not in a transaction")

        # Restore snapshot
        if self._transaction_snapshot:
            self._values = self._transaction_snapshot["values"].copy()
            self._modified = self._transaction_snapshot["modified"].copy()

        self._in_transaction = False
        self._transaction_snapshot = None

        # Clear cache since values changed
        self._clear_cache()

    def is_in_transaction(self) -> bool:
        """Check if currently in a transaction."""
        return self._in_transaction


class ParameterAccessor:
    """
    Parameter accessor that provides dict-like and attribute-like access to parameters.

    This class serves as a bridge between the new parameter system and the old
    MetaParams-style parameter access patterns. It provides backward compatibility
    by supporting both attribute access (obj.p.param_name) and dict-like access.
    """

    def __init__(self, param_manager: ParameterManager):
        """
        Initialize with a parameter manager.

        NOTE: Originally attempted to pre-create instance attributes for performance, but this causes parameter synchronization issues.
        When parameters are modified through other means (like broker.set_cash()), instance attributes won't update.
        Therefore maintain dynamic lookup to ensure latest values are always retrieved.
        """
        # Use object.__setattr__ to avoid our custom __setattr__
        object.__setattr__(self, "_param_manager", param_manager)
        object.__setattr__(self, "params", self)

        # Create a dict-like interface for _getitems() compatibility
        object.__setattr__(self, "_items_cache", None)

    def __getattribute__(self, name):
        if name.startswith("_") or name in _PARAMETER_ACCESSOR_DIRECT_ATTRS:
            return object.__getattribute__(self, name)
        param_manager = object.__getattribute__(self, "_param_manager")
        if (
            name in param_manager._descriptors
            or name in param_manager._values
            or name in param_manager._lazy_defaults
        ):
            return param_manager.get(name)
        try:
            return object.__getattribute__(self, name)
        except AttributeError:
            return param_manager.get(name)

    def __getattr__(self, name):
        """
        Get parameter value via attribute access.

        Always get latest value from param_manager to ensure consistency.
        All parameter accesses are dynamically looked up to guarantee latest values.
        """
        # Use object.__getattribute__ to avoid recursion during unpickling
        param_manager = object.__getattribute__(self, "_param_manager")
        return param_manager.get(name)

    def __getstate__(self):
        """Return normal instance state for Python 3.8/3.9 pickle protocols."""
        return object.__getattribute__(self, "__dict__").copy()

    def _ensure_dynamic_parameter(self, name):
        """Register an ad-hoc parameter name so legacy writes remain introspectable."""
        param_manager = object.__getattribute__(self, "_param_manager")
        if name not in param_manager._descriptors:
            param_manager._descriptors[name] = ParameterDescriptor(default=None, name=name)
            param_manager._defaults[name] = None

    def __setattr__(self, name, value):
        """Set parameter value via attribute access."""
        if name.startswith("_"):
            object.__setattr__(self, name, value)
        else:
            self._ensure_dynamic_parameter(name)
            self._param_manager.set(name, value)

    def __getitem__(self, name):
        """Get parameter value via dict-like access."""
        return self._param_manager.get(name)

    def __setitem__(self, name, value):
        """Set parameter value via dict-like access."""
        self._ensure_dynamic_parameter(name)
        self._param_manager.set(name, value)

    def __contains__(self, name):
        """Check if parameter exists."""
        return name in self._param_manager

    def __iter__(self):
        """Iterate over parameter names."""
        return iter(self._param_manager)

    def __len__(self):
        """Get number of parameters."""
        return len(self._param_manager)

    def get(self, name, default=None):
        """Get a parameter value with a default fallback."""
        return self._param_manager.get(name, default)

    def _get(self, name, default=None):
        """Backtrader-compatible alias for get()."""
        return self.get(name, default)

    def _getitems(self):
        """Get parameter items as list of tuples (name, value) for MetaParams compatibility."""
        return list(self._param_manager.items())

    def _getpairs(self):
        """Get current parameter values as an OrderedDict for MetaParams compatibility."""
        return OrderedDict(self._param_manager.items())

    def _gettuple(self):
        """Get current parameter values as a tuple of pairs."""
        return tuple(self._param_manager.items())

    def _getkeys(self):
        """Get parameter keys for MetaParams compatibility."""
        return list(self._param_manager.keys())

    def _getvalues(self):
        """Get parameter values for MetaParams compatibility."""
        return list(self._param_manager.values())

    def _getdefaults(self):
        """Get parameter default values in declaration order."""
        return [self._param_manager._defaults[name] for name in self._param_manager.keys()]

    def _getkwargsdefault(self):
        """Get parameter defaults as an OrderedDict in declaration order."""
        return OrderedDict(
            (name, self._param_manager._defaults[name]) for name in self._param_manager.keys()
        )

    def isdefault(self, pname):
        """Check whether a parameter currently has its default value."""
        defaults = self._getkwargsdefault()
        return self._get(pname) == defaults[pname]

    def notdefault(self, pname):
        """Check whether a parameter currently differs from its default value."""
        return not self.isdefault(pname)

    def _getkwargs(self, skip_=False):
        """
        Get parameters as keyword arguments for MetaParams compatibility.

        Args:
            skip_: Whether to skip parameters starting with underscore

        Returns:
            Dictionary of parameter names and values
        """
        kwargs = {}
        for name, value in self._param_manager.items():
            if skip_ and name.startswith("_"):
                continue
            kwargs[name] = value
        return kwargs

    def keys(self):
        """Get parameter names."""
        return list(self._param_manager.keys())

    def items(self):
        """Get parameter name-value pairs."""
        return list(self._param_manager.items())

    def values(self):
        """Get parameter values."""
        return list(self._param_manager.values())

    def to_dict(self):
        """Convert parameters to a plain dictionary."""
        return dict(self._param_manager.items())

    def __repr__(self):
        """String representation showing parameter values."""
        items = list(self._param_manager.items())
        return f"ParameterAccessor({dict(items)})"


def _normalize_legacy_params(params) -> "OrderedDict[str, Any]":
    """Normalize legacy params declarations into an ordered defaults mapping."""
    pairs: "OrderedDict[str, Any]" = OrderedDict()

    if params is None:
        return pairs
    if isinstance(params, dict):
        pairs.update(params)
        return pairs
    if hasattr(params, "_getpairs"):
        pairs.update(params._getpairs())
        return pairs
    if hasattr(params, "_gettuple"):
        pairs.update(dict(params._gettuple()))
        return pairs
    if hasattr(params, "_getitems"):
        pairs.update(dict(params._getitems()))
        return pairs
    if isinstance(params, (tuple, list)):
        for item in params:
            if isinstance(item, (tuple, list)) and len(item) >= 2:
                pairs[item[0]] = item[1]
            elif isinstance(item, string_types):
                pairs[item] = None
            elif hasattr(item, "__iter__") and not isinstance(item, string_types):
                item_list = list(item)
                if len(item_list) >= 2:
                    pairs[item_list[0]] = item_list[1]
        return pairs
    if hasattr(params, "items"):
        pairs.update(params.items())
        return pairs
    if hasattr(params, "__dict__"):
        for attr_name, attr_value in params.__dict__.items():
            if not attr_name.startswith("_") and not callable(attr_value):
                pairs[attr_name] = attr_value

    return pairs


# Capture framework-defined accessors while this module initializes.  Consumers
# can reject runtime replacements without mistaking a pre-import patch for the
# original implementation.
_INDEX_MANAGER_GET = ParameterManager.__dict__["get"]
_INDEX_MANAGER_GET_CODE = _INDEX_MANAGER_GET.__code__
_INDEX_MANAGER_GET_DEFAULTS = _INDEX_MANAGER_GET.__defaults__
_INDEX_ACCESSOR_GETATTRIBUTE = ParameterAccessor.__dict__["__getattribute__"]
_INDEX_ACCESSOR_GETATTRIBUTE_CODE = _INDEX_ACCESSOR_GETATTRIBUTE.__code__


class LegacyParamsSchema:
    """Callable legacy params schema backed by the modern parameter manager.

    The object keeps the old class-level params protocol (`_gettuple`,
    `_getpairs`, `_getkeys`) while creating instance-level `ParameterAccessor`
    objects. This removes the dynamic per-instance empty parameter classes that
    survived the metaclass-removal migration.
    """

    _ALIASES = {
        "period": ("periods", "window", "length"),
        "movav": ("_movav", "ma", "moving_average"),
        "_movav": ("movav", "ma", "moving_average"),
        "lookback": ("look_back", "lag"),
        "upperband": ("upper_band", "upper", "high_band"),
        "lowerband": ("lower_band", "lower", "low_band"),
        "fast": ("fast_period", "fastperiod"),
        "slow": ("slow_period", "slowperiod"),
        "signal": ("signal_period", "signalperiod"),
        "mult": ("multiplier",),
        "safediv": ("safe_div",),
        "safepct": ("safe_pct",),
    }

    def __init__(self, name: str = "Params", params=(), module: Optional[str] = None):
        """Build a schema from a legacy ``params`` declaration.

        Args:
            name: Class-like name exposed as ``__name__``/``__qualname__``.
            params: Legacy parameter tuples to normalise.
            module: Value exposed as ``__module__``; defaults to this module.
        """
        self.__name__ = str(name)
        self.__qualname__ = str(name)
        self.__module__ = module or __name__
        self._pairs = _normalize_legacy_params(params)

    def __call__(self, **kwargs):
        """Build a parameter accessor, adding unknown names as None defaults.

        Args:
            **kwargs: Parameter values; names absent from the schema are
                accepted and default to None.

        Returns:
            ParameterAccessor: Accessor over the resolved parameter set, with
            history and callbacks disabled.
        """
        all_pairs = self._pairs.copy()
        for name in kwargs:
            if name not in all_pairs:
                all_pairs[name] = None
        descriptors = {
            name: ParameterDescriptor(default=default, name=name)
            for name, default in all_pairs.items()
        }
        return ParameterAccessor(
            ParameterManager(
                descriptors,
                initial_values=kwargs,
                enable_history=False,
                enable_callbacks=False,
            )
        )

    def _getpairs(self):
        return self._pairs.copy()

    def _gettuple(self):
        return tuple(self._pairs.items())

    def _getkeys(self):
        return list(self._pairs.keys())

    def _getdefaults(self):
        return list(self._pairs.values())

    def _getitems(self):
        return self._pairs.items()

    def _getkwargsdefault(self):
        return self._getpairs()

    def _get(self, name, default=None):
        return self.get(name, default)

    def get(self, name, default=None):
        """Look a parameter up by name, falling back to its known aliases.

        Args:
            name: Parameter name or one of its entries in ``_ALIASES``.
            default: Value returned when the name and its aliases are absent.

        Returns:
            The parameter default, or ``default`` when nothing matched.
        """
        if name in self._pairs:
            return self._pairs[name]
        for canonical_name, aliases in self._ALIASES.items():
            if name in aliases and canonical_name in self._pairs:
                return self._pairs[canonical_name]
        return default

    def __getattr__(self, name):
        value = self.get(name, None)
        if value is not None or name in self._pairs:
            return value
        raise AttributeError(f"'{self.__class__.__name__}' object has no attribute '{name}'")

    def __contains__(self, name):
        return name in self._pairs

    def __getitem__(self, name):
        return self._pairs[name]

    def __iter__(self):
        return iter(self._pairs)

    def __len__(self):
        return len(self._pairs)

    def keys(self):
        """Return the declared parameter names.

        Returns:
            list[str]: Parameter names in declaration order.
        """
        return list(self._pairs.keys())

    def items(self):
        """Return the declared parameter name/default pairs.

        Returns:
            list[tuple[str, Any]]: Pairs in declaration order.
        """
        return list(self._pairs.items())

    def values(self):
        """Return the declared parameter defaults.

        Returns:
            list[Any]: Defaults in declaration order.
        """
        return list(self._pairs.values())

    def __repr__(self):
        return f"LegacyParamsSchema({dict(self._pairs)!r})"


def make_legacy_parameter_accessor(params=(), values=None, name: str = "Params"):
    """Create a legacy-compatible parameter accessor from old params declarations."""
    schema = LegacyParamsSchema(name=name, params=params)
    return schema(**(values or {}))


class ParameterizedBase:
    """
    Enhanced base class for objects with parameters - without metaclass.

    This class provides the modern parameter system interface while maintaining
    backward compatibility with the old MetaParams-based system. It uses
    regular class mechanisms instead of metaclass.
    """

    def __init_subclass__(cls, **kwargs):
        """
        Called when a class is subclassed. Replaces metaclass functionality.

        This method sets up the class for lazy parameter descriptor resolution
        to avoid inheritance contamination issues.
        """
        super().__init_subclass__(**kwargs)

        # Don't compute _parameter_descriptors here - do it lazily
        # This prevents child class definitions from affecting parent classes
        cls._parameter_descriptors = None  # Mark as not computed
        cls._parameter_descriptors_computed = False

        # Check for MetaParams compatibility
        cls._has_metaparams_heritage = any(
            hasattr(base, "params") and hasattr(getattr(base, "params", None), "_getitems")
            for base in cls.__mro__[1:]  # Skip self
        )

    @classmethod
    def _compute_parameter_descriptors(cls) -> Dict[str, "ParameterDescriptor"]:
        """
        Compute parameter descriptors for this class on-demand.

        This is called lazily to avoid inheritance contamination issues
        that occur when descriptors are computed during class definition.
        """
        if cls._parameter_descriptors_computed:
            return cast(Dict[str, "ParameterDescriptor"], cls._parameter_descriptors)

        # Create a completely new _parameter_descriptors for this class
        # Each class must have its own independent dictionary

        # STEP 1: Collect all parameters from the inheritance hierarchy
        all_params: Dict[str, "ParameterDescriptor"] = {}
        cls._collect_inherited_descriptors(all_params)

        # STEP 2/3: Add descriptors / legacy params from the current class
        # (highest precedence): these override inherited parameters by name.
        cls._collect_own_descriptors(all_params)

        # STEP 4: Set the final descriptors for this class and mark as computed
        cls._parameter_descriptors = all_params
        cls._parameter_descriptors_computed = True

        return all_params

    @classmethod
    def _collect_inherited_descriptors(cls, all_params: Dict[str, "ParameterDescriptor"]) -> None:
        """STEP 1: gather descriptors / legacy params from base classes.

        Processes base classes from least specific to most specific (reverse
        MRO) so more specific classes override less specific ones. Mutates
        ``all_params`` in place. Extracted verbatim from
        ``_compute_parameter_descriptors``; behavior unchanged.
        """
        # Process base classes from least specific to most specific
        # This way, more specific classes override less specific ones
        for base_cls in reversed(cls.__mro__[1:-1]):  # Skip cls and object, reverse order
            # FIRST: Look for parameter descriptors directly defined in this base class
            if hasattr(base_cls, "__dict__"):
                for attr_name, attr_value in base_cls.__dict__.items():
                    if isinstance(attr_value, ParameterDescriptor):
                        # More specific classes override less specific ones
                        # Since we process from least to most specific, always update
                        all_params[attr_name] = attr_value

            # SECOND: Look for legacy params tuple in this base class
            if hasattr(base_cls, "__dict__") and "params" in base_cls.__dict__:
                base_params = base_cls.__dict__["params"]
                if isinstance(base_params, (tuple, list)):
                    for param_def in base_params:
                        if isinstance(param_def, (tuple, list)) and len(param_def) >= 2:
                            param_name, param_default = param_def[0], param_def[1]
                            # More specific classes override less specific ones
                            # Since we process from least to most specific, always update
                            all_params[param_name] = ParameterDescriptor(
                                default=param_default, name=param_name
                            )

    @classmethod
    def _collect_own_descriptors(cls, all_params: Dict[str, "ParameterDescriptor"]) -> None:
        """STEP 2/3: gather descriptors / legacy params from the current class.

        Current-class definitions have highest precedence and override any
        inherited parameter with the same name. Mutates ``all_params`` in
        place. Extracted verbatim from ``_compute_parameter_descriptors``;
        behavior unchanged.
        """
        # STEP 2: Add descriptors from the current class (highest precedence)
        # These override any inherited parameters with the same name
        if hasattr(cls, "__dict__"):
            for attr_name, attr_value in cls.__dict__.items():
                if isinstance(attr_value, ParameterDescriptor):
                    all_params[attr_name] = attr_value
                    # Ensure descriptor has proper name set
                    if attr_value.name is None:
                        attr_value.name = attr_name
                        attr_value._attr_name = f"_param_{attr_name}"

        # STEP 3: Handle legacy params definition in current class
        if hasattr(cls, "__dict__") and "params" in cls.__dict__:
            current_params = cls.__dict__["params"]
            if isinstance(current_params, (tuple, list)):
                for param_def in current_params:
                    if isinstance(param_def, (tuple, list)) and len(param_def) >= 2:
                        param_name, param_default = param_def[0], param_def[1]
                        # Current class params override inherited ones
                        all_params[param_name] = ParameterDescriptor(
                            default=param_default, name=param_name
                        )

    def __init__(self, **kwargs):
        """Initialize the parameterized object."""
        # Initialize parent first
        super().__init__()

        # Get parameter descriptors from the class hierarchy
        descriptors = self._compute_parameter_descriptors()

        if descriptors:
            # Use the modern parameter system
            self._init_with_new_system(descriptors, kwargs)
        else:
            # Fall back to compatibility mode if needed
            legacy_params = getattr(self, "params", ())
            if legacy_params:
                # Convert legacy params to descriptors
                legacy_descriptors = ParamsBridge.convert_legacy_params_tuple(legacy_params)
                self._init_with_metaparams_compatibility(legacy_descriptors, kwargs)
            else:
                # No parameters at all
                self._param_manager = ParameterManager({})

        # Set up parameter accessor as 'p' for backward compatibility
        if hasattr(self, "_param_manager"):
            self.p = ParameterAccessor(self._param_manager)
            # Also create 'params' accessor for full compatibility
            self.params = self.p
        else:
            self.p = None
            self.params = None

    def _get_parameter_descriptors(self) -> Dict[str, ParameterDescriptor]:
        """
        Get parameter descriptors from the class hierarchy.

        Returns:
            Dictionary of parameter descriptors
        """
        return self.__class__._compute_parameter_descriptors()

    def _init_with_metaparams_compatibility(
        self, descriptors: Dict[str, ParameterDescriptor], kwargs: Dict[str, Any]
    ):
        """
        Initialize with MetaParams compatibility mode.

        Args:
            descriptors: Parameter descriptors
            kwargs: Initialization keyword arguments
        """
        # Initialize the new parameter manager
        self._param_manager = ParameterManager(
            descriptors, enable_history=True, enable_callbacks=True
        )

        # Handle inheritance from MetaParams-based classes
        if self._has_metaparams_heritage:
            for base in self.__class__.__mro__[1:]:  # Skip self
                if hasattr(base, "params") and hasattr(getattr(base, "params", None), "_getitems"):
                    # Extract parameters from MetaParams base
                    try:
                        for param_name, param_default in base.params._getitems():
                            if param_name not in descriptors:
                                # Create a descriptor for the MetaParams parameter
                                descriptors[param_name] = ParameterDescriptor(
                                    default=param_default, name=param_name
                                )
                                self._param_manager._descriptors[param_name] = descriptors[
                                    param_name
                                ]
                                self._param_manager._defaults[param_name] = param_default
                                self._inheritance_sources[param_name] = base
                    except (AttributeError, TypeError):
                        # Skip if _getitems() doesn't work as expected
                        logger.debug("parameters:1559 ignored AttributeError,TypeError")

        # Separate parameter kwargs from other kwargs
        param_kwargs = {}
        other_kwargs = {}

        for key, value in kwargs.items():
            if key in descriptors or key in self._param_manager._descriptors:
                param_kwargs[key] = value
            else:
                other_kwargs[key] = value

        # Set parameter values with enhanced validation
        if param_kwargs:
            try:
                self._param_manager.update(param_kwargs)
            except Exception as e:
                logger.debug("parameters:1576 fallback on Exception")
                self._handle_initialization_error(e)

        self._validate_parameter_defaults(descriptors, param_kwargs)

        # Return other kwargs for parent class initialization
        return other_kwargs

    def _init_with_new_system(
        self, descriptors: Dict[str, ParameterDescriptor], kwargs: Dict[str, Any]
    ):
        """
        Initialize with the new parameter system only.

        Args:
            descriptors: Parameter descriptors
            kwargs: Initialization keyword arguments
        """
        self._param_manager = ParameterManager(
            descriptors, enable_history=True, enable_callbacks=True
        )

        # Separate parameter kwargs from other kwargs
        param_kwargs = {}
        other_kwargs = {}

        for key, value in kwargs.items():
            if key in descriptors:
                param_kwargs[key] = value
            else:
                other_kwargs[key] = value

        # Set parameter values
        if param_kwargs:
            try:
                self._param_manager.update(param_kwargs)
            except Exception as e:
                logger.debug("parameters:1610 fallback on Exception")
                self._handle_initialization_error(e)

        self._validate_parameter_defaults(descriptors, param_kwargs)

        # Return other kwargs for parent class initialization
        return other_kwargs

    def _validate_parameter_defaults(self, descriptors, overrides):
        """Validate and normalize missing defaults after overrides are applied."""
        for name, descriptor in descriptors.items():
            if name not in overrides:
                try:
                    value = descriptor.normalize(self._param_manager.get(name))
                    self._param_manager._value_cache[name] = value
                except (ValueError, TypeError) as e:
                    self._handle_initialization_error(e)

    def _handle_initialization_error(self, error: Exception):
        """
        Handle initialization errors with enhanced error messages.

        Args:
            error: The original exception
        """
        error_msg = f"Parameter initialization failed for {self.__class__.__name__}: {error}"

        # Add helpful information about available parameters
        if hasattr(self, "_param_manager"):
            available_params = list(self._param_manager.keys())
            if available_params:
                error_msg += f". Available parameters: {available_params}"

        # Re-raise with enhanced message
        if isinstance(error, (ValueError, TypeError)):
            raise type(error)(error_msg) from error
        raise ValueError(error_msg) from error

    # Parameter access methods for backward compatibility and convenience
    def get_param(self, name: str, default: Any = None) -> Any:
        """
        Get parameter value with fallback.

        Args:
            name: Parameter name
            default: Default value if parameter not found

        Returns:
            Parameter value
        """
        try:
            return object.__getattribute__(self, "_param_manager").get(name, default)
        except AttributeError:
            return default

    def set_param(self, name: str, value: Any, validate: bool = True) -> None:
        """
        Set parameter value with optional validation.

        Args:
            name: Parameter name
            value: Parameter value
            validate: Whether to perform validation

        Raises:
            AttributeError: If parameter manager not initialized
            ValueError: If validation fails
        """
        try:
            param_manager = object.__getattribute__(self, "_param_manager")
        except AttributeError:
            logger.debug("parameters: param manager not initialized, re-raising")
            raise AttributeError(
                f"Parameter manager not initialized for {self.__class__.__name__}"
            ) from None

        try:
            param_manager.set(name, value, skip_validation=not validate)
        except Exception as e:
            logger.error("parameters:1675 re-raising Exception", exc_info=True)
            raise ValueError(f"Failed to set parameter '{name}' to {value}: {e}") from e

    def get_param_info(self) -> Dict[str, Dict[str, Any]]:
        """
        Get comprehensive information about all parameters.

        Returns:
            Dictionary with parameter information
        """
        try:
            param_manager = object.__getattribute__(self, "_param_manager")
        except AttributeError:
            return {}

        info = {}
        for name in param_manager.keys():
            inheritance_info = param_manager.get_inheritance_info(name)
            if inheritance_info:
                info[name] = inheritance_info
            else:
                # Fallback for parameters without inheritance info
                info[name] = {
                    "name": name,
                    "current_value": param_manager.get(name),
                    "type": "unknown",
                }

        return info

    def validate_params(self) -> List[str]:
        """
        Validate all parameters and return list of validation errors.

        Returns:
            List of validation error messages (empty if all valid)
        """
        if not hasattr(self, "_param_manager"):
            return []

        errors = []
        for name, descriptor in self._param_manager._descriptors.items():
            current_value = self._param_manager.get(name)
            if not descriptor.validate(current_value):
                errors.append(f"Parameter '{name}' has invalid value: {current_value}")

        return errors

    def reset_param(self, name: str) -> None:
        """
        Reset parameter to its default value.

        Args:
            name: Parameter name

        Raises:
            AttributeError: If parameter manager not initialized
            ValueError: If parameter doesn't exist or is locked
        """
        if not hasattr(self, "_param_manager"):
            raise AttributeError(f"Parameter manager not initialized for {self.__class__.__name__}")

        try:
            self._param_manager.reset(name)
        except Exception as e:
            logger.error("parameters:1739 re-raising Exception", exc_info=True)
            raise ValueError(f"Failed to reset parameter '{name}': {e}") from e

    def reset_all_params(self) -> None:
        """Reset all parameters to their default values."""
        if hasattr(self, "_param_manager"):
            for name in list(self._param_manager.keys()):
                try:
                    self._param_manager.reset(name)
                except Exception as e:
                    logger.debug("Failed to reset parameter '%s': %s", name, e)

    def get_modified_params(self) -> Dict[str, Any]:
        """
        Get parameters that have been modified from their defaults.

        Returns:
            Dictionary of modified parameter names and values
        """
        if not hasattr(self, "_param_manager"):
            return {}

        modified = {}
        for name in self._param_manager._modified:
            modified[name] = self._param_manager.get(name)

        return modified

    def copy_params_from(
        self,
        other: "ParameterizedBase",
        param_names: Optional[List[str]] = None,
        exclude: Optional[List[str]] = None,
    ) -> None:
        """
        Copy parameters from another ParameterizedBase instance.

        Args:
            other: Source object to copy parameters from
            param_names: Specific parameter names to copy (None for all)
            exclude: Parameter names to exclude from copying
        """
        if not hasattr(self, "_param_manager") or not hasattr(other, "_param_manager"):
            return

        # Determine which parameters to copy
        if param_names is None:
            param_names = list(other._param_manager.keys())

        if exclude:
            param_names = [name for name in param_names if name not in exclude]

        # Copy parameters
        for name in param_names:
            if (
                name in self._param_manager._descriptors
                and name in other._param_manager._descriptors
            ):
                try:
                    value = other._param_manager.get(name)
                    self._param_manager.set(name, value)
                except Exception as e:
                    logger.debug("Failed to copy parameter '%s': %s", name, e)

    def __repr__(self) -> str:
        """Enhanced string representation with parameter information."""
        class_name = self.__class__.__name__
        if hasattr(self, "_param_manager") and self._param_manager:
            param_count = len(self._param_manager)
            return f"{class_name}(parameters={param_count})"
        return f"{class_name}(no_parameters)"


# CRITICAL FIX: Picklable validator classes for multiprocessing support
# Local functions returned by Int() and Float() cannot be pickled,
# causing failures in strategy optimization (optstrategy).


class _IntValidator:
    """
    Integer validator that can be pickled for multiprocessing.

    CRITICAL FIX: Class-based validator instead of closure to support pickling.
    """

    def __init__(self, min_val=None, max_val=None):
        """Initialize the integer validator.

        Args:
            min_val: Minimum allowed value (inclusive). None means no minimum.
            max_val: Maximum allowed value (inclusive). None means no maximum.
        """
        self.min_val = min_val
        self.max_val = max_val

    def __call__(self, value):
        """Validate that value is an integer within the specified range.

        Args:
            value: Value to validate.

        Returns:
            True if value is a valid integer within range, False otherwise.
        """
        if not isinstance(value, int) or isinstance(value, bool):
            return False
        if self.min_val is not None and value < self.min_val:
            return False
        if self.max_val is not None and value > self.max_val:
            return False
        return True

    def __reduce__(self):
        """Support pickling for multiprocessing."""
        return (_IntValidator, (self.min_val, self.max_val))


class _FloatValidator:
    """
    Float validator that can be pickled for multiprocessing.

    CRITICAL FIX: Class-based validator instead of closure to support pickling.
    """

    def __init__(self, min_val=None, max_val=None):
        """Initialize the float validator.

        Args:
            min_val: Minimum allowed value (inclusive). None means no minimum.
            max_val: Maximum allowed value (inclusive). None means no maximum.
        """
        self.min_val = min_val
        self.max_val = max_val

    def __call__(self, value):
        """Validate that value is a float within the specified range.

        Args:
            value: Value to validate.

        Returns:
            True if value is a valid numeric type within range, False otherwise.
        """
        # Only accept actual numeric types, not strings
        if not isinstance(value, (int, float)):
            return False
        if self.min_val is not None and value < self.min_val:
            return False
        if self.max_val is not None and value > self.max_val:
            return False
        return True

    def __reduce__(self):
        """Support pickling for multiprocessing."""
        return (_FloatValidator, (self.min_val, self.max_val))


class _BoolValidator:
    """
    Boolean validator that can be pickled for multiprocessing.

    CRITICAL FIX: Class-based validator instead of closure to support pickling.
    """

    def __call__(self, value):
        """Boolean validator that accepts various boolean representations."""
        if isinstance(value, bool):
            return True
        if value in (0, 1, "True", "False", "true", "false", "TRUE", "FALSE"):
            return True
        return False

    def __reduce__(self):
        """Support pickling for multiprocessing."""
        return (_BoolValidator, ())


class _StringValidator:
    """
    String validator that can be pickled for multiprocessing.

    CRITICAL FIX: Class-based validator instead of closure to support pickling.
    """

    def __init__(self, min_length=None, max_length=None):
        """Initialize the string validator.

        Args:
            min_length: Minimum allowed string length. None means no minimum.
            max_length: Maximum allowed string length. None means no maximum.
        """
        self.min_length = min_length
        self.max_length = max_length

    def __call__(self, value):
        """Validate that value is a string within the specified length range.

        Args:
            value: Value to validate.

        Returns:
            True if value is a string with valid length, False otherwise.
        """
        if not isinstance(value, string_types):
            return False
        if self.min_length is not None and len(value) < self.min_length:
            return False
        if self.max_length is not None and len(value) > self.max_length:
            return False
        return True

    def __reduce__(self):
        """Support pickling for multiprocessing."""
        return (_StringValidator, (self.min_length, self.max_length))


class _OneOfValidator:
    """
    OneOf validator that can be pickled for multiprocessing.

    CRITICAL FIX: Class-based validator instead of closure to support pickling.
    """

    def __init__(self, choices):
        """Initialize the OneOf validator.

        Args:
            choices: Tuple or list of allowed values.
        """
        self.choices = choices

    def __call__(self, value):
        """Validate that value is one of the allowed choices.

        Args:
            value: Value to validate.

        Returns:
            True if value is in the allowed choices, False otherwise.
        """
        return value in self.choices

    def __reduce__(self):
        """Support pickling for multiprocessing."""
        return (_OneOfValidator, (self.choices,))


# Convenience functions for creating parameter descriptors with validation
def Int(min_val: Optional[int] = None, max_val: Optional[int] = None) -> Callable[[Any], bool]:
    """
    Create an integer validator function.

    Args:
        min_val: Minimum allowed value
        max_val: Maximum allowed value

    Returns:
        Validator function for integer parameters
    """
    return _IntValidator(min_val, max_val)


def Float(
    min_val: Optional[float] = None, max_val: Optional[float] = None
) -> Callable[[Any], bool]:
    """
    Create a float validator function.

    Args:
        min_val: Minimum allowed value
        max_val: Maximum allowed value

    Returns:
        Validator function for float parameters
    """
    return _FloatValidator(min_val, max_val)


# Convenience functions for creating typed parameter descriptors
def FloatParam(
    default=None, min_val: Optional[float] = None, max_val: Optional[float] = None, doc: str = None
) -> ParameterDescriptor:
    """Create a float parameter descriptor with validation."""
    return ParameterDescriptor(
        default=default, type_=float, validator=Float(min_val, max_val), doc=doc
    )


def BoolParam(default=None, doc: str = None) -> ParameterDescriptor:
    """Create a boolean parameter descriptor."""
    return ParameterDescriptor(default=default, type_=bool, validator=_BoolValidator(), doc=doc)


def StringParam(
    default=None,
    min_length: Optional[int] = None,
    max_length: Optional[int] = None,
    doc: str = None,
) -> ParameterDescriptor:
    """Create a string parameter descriptor with length validation."""
    return ParameterDescriptor(
        default=default, type_=str, validator=String(min_length, max_length), doc=doc
    )


def String(
    min_length: Optional[int] = None, max_length: Optional[int] = None
) -> Callable[[Any], bool]:
    """
    Create a string validator function.

    Args:
        min_length: Minimum allowed string length
        max_length: Maximum allowed string length

    Returns:
        Validator function for string parameters
    """
    return _StringValidator(min_length, max_length)


def Bool() -> Callable[[Any], bool]:
    """
    Create a boolean validator function.

    Returns:
        Validator function for boolean parameters
    """
    return _BoolValidator()


def OneOf(*choices) -> Callable[[Any], bool]:
    """
    Create a validator that checks if value is one of the given choices.

    Args:
        *choices: Allowed values

    Returns:
        Validator function
    """
    return _OneOfValidator(choices)


def create_param_descriptor(name: str, default: Any = None, doc: str = None) -> ParameterDescriptor:
    """
    Create a basic parameter descriptor.

    Args:
        name: Parameter name
        default: Default value
        doc: Documentation string

    Returns:
        ParameterDescriptor instance
    """
    return ParameterDescriptor(default=default, name=name, doc=doc)


def derive_params(base_params, new_params, other_base_params=None):
    """
    Derive parameters by combining base parameters with new ones.

    Args:
        base_params: Base parameter descriptors or tuples
        new_params: New parameter descriptors or tuples
        other_base_params: Additional base parameters

    Returns:
        Dictionary of combined parameter descriptors
    """
    combined_params = {}

    # Add base parameters
    if hasattr(base_params, "_parameter_descriptors"):
        combined_params.update(base_params._parameter_descriptors)
    elif hasattr(base_params, "__mro__"):
        # It's a class, collect from all bases
        for base in base_params.__mro__:
            if hasattr(base, "_parameter_descriptors"):
                combined_params.update(base._parameter_descriptors)

    # Add new parameters
    if isinstance(new_params, (list, tuple)):
        for i, param in enumerate(new_params):
            if isinstance(param, (list, tuple)) and len(param) >= 2:
                name, default = param[0], param[1]
                combined_params[name] = ParameterDescriptor(default=default, name=name)
            else:
                # Handle other formats as needed
                pass

    return combined_params


class ParamsBridge:
    """
    Bridge class for transitioning from MetaParams to new parameter system.

    This class provides utilities for converting between the old MetaParams
    system and the new descriptor-based system during the migration period.
    """

    @staticmethod
    def extract_params_from_metaparams_class(cls) -> Dict[str, ParameterDescriptor]:
        """
        Extract parameter descriptors from a MetaParams-based class.

        Args:
            cls: Class with MetaParams-based parameters

        Returns:
            Dictionary of parameter descriptors
        """
        descriptors = {}

        if hasattr(cls, "params") and hasattr(cls.params, "_getitems"):
            for param_name, param_default in cls.params._getitems():
                descriptors[param_name] = ParameterDescriptor(
                    default=param_default,
                    name=param_name,
                    doc=f"Migrated from MetaParams class {cls.__name__}",
                )

        return descriptors

    @staticmethod
    def convert_legacy_params_tuple(params_tuple) -> Dict[str, ParameterDescriptor]:
        """
        Convert legacy params tuple to parameter descriptors.

        Args:
            params_tuple: Legacy params tuple like (('param1', 10), ('param2', 'value'))

        Returns:
            Dictionary of parameter descriptors
        """
        descriptors = {}

        if isinstance(params_tuple, (tuple, list)):
            for param_def in params_tuple:
                if isinstance(param_def, (tuple, list)) and len(param_def) >= 2:
                    param_name, param_default = param_def[0], param_def[1]

                    # Try to infer type from default value
                    param_type = type(param_default) if param_default is not None else None

                    descriptors[param_name] = ParameterDescriptor(
                        default=param_default,
                        type_=param_type,
                        name=param_name,
                        doc="Converted from legacy params tuple",
                    )

        return descriptors

    @staticmethod
    def create_compatibility_wrapper(metaparams_class):
        """
        Create a compatibility wrapper for MetaParams-based classes.

        Args:
            metaparams_class: Original MetaParams-based class

        Returns:
            New class that uses the modern parameter system
        """
        # Extract existing parameters
        descriptors = ParamsBridge.extract_params_from_metaparams_class(metaparams_class)

        # Create new class with descriptor-based parameters
        class_name = f"Modern{metaparams_class.__name__}"

        # Build class namespace
        namespace = {
            "__module__": metaparams_class.__module__,
            "__doc__": f"Modernized version of {metaparams_class.__name__} with descriptor-based parameters",
        }

        # Add parameter descriptors to namespace
        for name, descriptor in descriptors.items():
            namespace[name] = descriptor

        # Create the new class using regular class creation (no metaclass)
        new_class = type(class_name, (ParameterizedBase,), namespace)

        return new_class


class ParameterValidationError(ValueError):
    """Specific exception for parameter validation errors."""

    def __init__(
        self,
        parameter_name: str,
        value: Any,
        expected_type: Optional[Type] = None,
        additional_info: str = "",
    ):
        """Initialize a parameter validation error.

        Args:
            parameter_name: Name of the parameter that failed validation.
            value: The invalid value that was provided.
            expected_type: Expected type for the parameter (optional).
            additional_info: Additional error information (optional).
        """
        self.parameter_name = parameter_name
        self.value = value
        self.expected_type = expected_type

        message = f"Validation failed for parameter '{parameter_name}' with value {value}"
        if expected_type:
            message += f" (expected type: {expected_type.__name__})"
        if additional_info:
            message += f". {additional_info}"

        super().__init__(message)


class ParameterAccessError(AttributeError):
    """Specific exception for parameter access errors."""

    def __init__(self, parameter_name: str, class_name: str, available_params: List[str]):
        """Initialize a parameter access error.

        Args:
            parameter_name: Name of the parameter that was not found.
            class_name: Name of the class where access was attempted.
            available_params: List of available parameter names.
        """
        self.parameter_name = parameter_name
        self.class_name = class_name
        self.available_params = available_params

        message = f"Parameter '{parameter_name}' not found in {class_name}"
        if available_params:
            message += f". Available parameters: {available_params}"
        else:
            message += ". No parameters are available"

        super().__init__(message)


def validate_parameter_compatibility(old_class, new_class) -> Dict[str, Any]:
    """
    Validate compatibility between old MetaParams class and new descriptor-based class.

    Args:
        old_class: Original MetaParams-based class
        new_class: New descriptor-based class

    Returns:
        Dictionary with compatibility analysis results
    """
    results = {
        "compatible": True,
        "missing_params": [],
        "extra_params": [],
        "type_mismatches": [],
        "default_mismatches": [],
    }

    # Get old parameters
    old_params = {}
    if hasattr(old_class, "params") and hasattr(old_class.params, "_getitems"):
        old_params = dict(old_class.params._getitems())

    # Get new parameters
    new_params = {}
    if hasattr(new_class, "_parameter_descriptors"):
        new_params = {name: desc.default for name, desc in new_class._parameter_descriptors.items()}

    # Check for missing parameters
    for name in old_params:
        if name not in new_params:
            results["missing_params"].append(name)
            results["compatible"] = False

    # Check for extra parameters
    for name in new_params:
        if name not in old_params:
            results["extra_params"].append(name)

    # Check for default value mismatches
    for name in old_params:
        if name in new_params:
            if old_params[name] != new_params[name]:
                results["default_mismatches"].append(
                    {
                        "param": name,
                        "old_default": old_params[name],
                        "new_default": new_params[name],
                    }
                )

    return results
