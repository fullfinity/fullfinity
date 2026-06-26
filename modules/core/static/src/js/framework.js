/**
 * Fullfinity Frontend Framework
 *
 * A lightweight component framework built on Preact for building
 * extensible website components across modules.
 *
 * Features:
 * - Component registry (modules register, others discover)
 * - Patch system with priority, conditions, and _super support
 * - Slots/extension points for injecting UI into components
 * - Method-level patching for class-based components
 * - Event bus (cross-module communication)
 * - Reactive stores (shared state)
 * - Auto-mounting of components from data attributes
 *
 * Usage:
 *
 *   // Register a functional component
 *   fullfinity.registry.component('ProductCard', function({ productId }) {
 *     const { useState, html } = fullfinity;
 *     const [qty, setQty] = useState(1);
 *     return html`<div>...</div>`;
 *   });
 *
 *   // Patch a component (wrapping style)
 *   fullfinity.patch('ProductCard', (Original) => function(props) {
 *     const { html } = fullfinity;
 *     return html`
 *       <div>
 *         ${Original(props)}
 *         <span class="loyalty-badge">+10 pts</span>
 *       </div>
 *     `;
 *   }, { priority: 20, id: 'loyalty-badge' });
 *
 *   // Patch with dependencies
 *   fullfinity.patch('ProductCard', addDiscountBadge, {
 *     id: 'discount-badge',
 *     after: 'loyalty-badge',  // Run after loyalty-badge patch
 *     when: () => window.discountsEnabled
 *   });
 *
 *   // Remove a patch
 *   fullfinity.unpatch('ProductCard', 'loyalty-badge');
 *
 *   // Register into a slot
 *   fullfinity.registry.slot('ProductCard:afterPrice', LoyaltyPoints, { priority: 10 });
 *
 *   // Method-level patching for class components
 *   fullfinity.patchMethod('CartWidget', 'computeTotal', function(_super, items) {
 *     const total = _super(items);
 *     return total * 0.9;  // 10% discount
 *   });
 *
 *   // Use stores for shared state
 *   fullfinity.registry.store('cart', {
 *     items: [],
 *     add(item) { this.items.push(item); fullfinity.bus.emit('cart:updated'); }
 *   });
 *
 *   // Listen for events
 *   fullfinity.bus.on('cart:updated', () => console.log('Cart changed!'));
 *
 *   // In HTML (Jinja2 template)
 *   <div data-component="ProductCard" data-props='{"productId": 123}'></div>
 */

import {
  h,
  render,
  useState,
  useEffect,
  useRef,
  useCallback,
  useMemo,
  signal,
  computed,
  effect,
  htm
} from '../../dist/js/vendor.bundle.js';

// Bind htm to Preact's h function
const html = htm.bind(h);

// ============================================================================
// Component Registry
// ============================================================================

const registry = {
  _components: {},    // Patched components (what gets mounted)
  _originals: {},     // Original unpatched components
  _stores: {},
  _slots: {},         // Extension point slots

  /**
   * Register or retrieve a component
   * @param {string} name - Component name (e.g., 'ProductCard')
   * @param {Function} [definition] - Component function (if registering)
   * @returns {Function|undefined} - Component function (if retrieving)
   */
  component(name, definition) {
    if (definition !== undefined) {
      // Store the original for rebuilding after patches
      this._originals[name] = definition;
      this._components[name] = definition;

      // Apply any deferred patches
      if (deferredPatches[name] && deferredPatches[name].length > 0) {
        rebuildComponent(name);
      } else {
        mountComponent(name);
      }

      // Apply any deferred method patches
      if (deferredMethodPatches[name]) {
        applyMethodPatches(name);
      }
    }
    return this._components[name];
  },

  /**
   * Get the original unpatched component
   * @param {string} name - Component name
   * @returns {Function|undefined}
   */
  getOriginal(name) {
    return this._originals[name];
  },

  /**
   * Register or retrieve a store
   * @param {string} name - Store name (e.g., 'cart')
   * @param {Object} [definition] - Store object (if registering)
   * @returns {Object|undefined} - Store object (if retrieving)
   */
  store(name, definition) {
    if (definition !== undefined) {
      this._stores[name] = definition;
    }
    return this._stores[name];
  },

  /**
   * Register a component into an extension slot
   * Slots allow multiple addons to inject UI into predefined extension points.
   * Automatically triggers re-render of components using this slot.
   *
   * @param {string} slotName - Slot name (e.g., 'ProductCard:afterPrice')
   * @param {Function} component - Component to inject
   * @param {Object} [options] - Options
   * @param {number} [options.priority=10] - Lower priority runs first
   * @param {string} [options.id] - Unique identifier for removal
   * @param {Function} [options.when] - Condition function, slot only renders if returns true
   */
  slot(slotName, component, { priority = 10, id, when } = {}) {
    if (!this._slots[slotName]) {
      this._slots[slotName] = [];
    }
    this._slots[slotName].push({ component, priority, id, when });
    this._slots[slotName].sort((a, b) => a.priority - b.priority);

    // Notify slot change - components using useSlot will re-render
    bus.emit(`slot:${slotName}:updated`);
  },

  /**
   * Remove a component from a slot
   * @param {string} slotName - Slot name
   * @param {string} id - ID of the slot entry to remove
   */
  removeSlot(slotName, id) {
    if (!this._slots[slotName]) return;
    this._slots[slotName] = this._slots[slotName].filter(s => s.id !== id);
  },

  /**
   * Get all components registered in a slot (respecting conditions)
   * @param {string} slotName - Slot name
   * @returns {Function[]} - Array of component functions
   */
  getSlot(slotName) {
    const entries = this._slots[slotName] || [];
    return entries
      .filter(entry => !entry.when || entry.when())
      .map(entry => entry.component);
  },

  /**
   * Check if a component exists
   * @param {string} name - Component name
   * @returns {boolean}
   */
  hasComponent(name) {
    return name in this._components;
  },

  /**
   * Check if a store exists
   * @param {string} name - Store name
   * @returns {boolean}
   */
  hasStore(name) {
    return name in this._stores;
  },

  /**
   * Get all registered component names
   * @returns {string[]}
   */
  listComponents() {
    return Object.keys(this._components);
  },

  /**
   * Get all registered store names
   * @returns {string[]}
   */
  listStores() {
    return Object.keys(this._stores);
  },

  /**
   * Get all slot names for a component
   * @param {string} componentName - Component name prefix
   * @returns {string[]}
   */
  listSlots(componentName) {
    const prefix = componentName ? `${componentName}:` : '';
    return Object.keys(this._slots).filter(name => name.startsWith(prefix));
  }
};

// ============================================================================
// Patch System
// ============================================================================

// Store patches (both pending and applied)
const deferredPatches = {};

/**
 * Topological sort for patches with 'after' dependencies
 * @param {Array} patches - Array of patch entries
 * @returns {Array} - Sorted array
 */
function sortPatches(patches) {
  // First sort by priority
  const sorted = [...patches].sort((a, b) => a.priority - b.priority);

  // Then apply topological sort for 'after' dependencies
  const result = [];
  const pending = new Set(sorted);
  const ids = new Map(sorted.filter(p => p.id).map(p => [p.id, p]));

  while (pending.size > 0) {
    let added = false;
    for (const patch of pending) {
      // Check if all 'after' dependencies are satisfied
      const afterDeps = Array.isArray(patch.after) ? patch.after : (patch.after ? [patch.after] : []);
      const depsResolved = afterDeps.every(depId => {
        const dep = ids.get(depId);
        return !dep || !pending.has(dep);
      });

      if (depsResolved) {
        result.push(patch);
        pending.delete(patch);
        added = true;
      }
    }

    // Circular dependency detection
    if (!added && pending.size > 0) {
      console.warn('[fullfinity] Circular patch dependency detected, adding remaining patches in priority order');
      for (const patch of pending) {
        result.push(patch);
      }
      break;
    }
  }

  return result;
}

/**
 * Rebuild a component by applying all patches in order
 * @param {string} name - Component name
 */
function rebuildComponent(name) {
  const original = registry._originals[name];
  if (!original) return;

  const patches = deferredPatches[name] || [];
  const sortedPatches = sortPatches(patches);

  let Comp = original;
  for (const { patcher, when } of sortedPatches) {
    // Skip if condition is not met
    if (when && !when()) continue;
    Comp = patcher(Comp);
  }

  registry._components[name] = Comp;
  mountComponent(name);
}

/**
 * Patch an existing component to extend its behavior
 *
 * @param {string} name - Component name to patch
 * @param {Function} patcher - Function: (Original) => PatchedComponent
 * @param {Object} [options] - Patch options
 * @param {number} [options.priority=10] - Lower priority runs first
 * @param {string} [options.id] - Unique identifier for this patch (required for unpatch/after)
 * @param {string|string[]} [options.after] - Run after patch(es) with these ID(s)
 * @param {Function} [options.when] - Condition function, patch only applies if returns true
 *
 * @example
 *   // Basic wrapping
 *   patch('ProductCard', (Original) => function(props) {
 *     return html`
 *       <div class="wrapper">
 *         ${Original(props)}
 *         <span>Extra content</span>
 *       </div>
 *     `;
 *   });
 *
 * @example
 *   // With options
 *   patch('ProductCard', addLoyaltyBadge, {
 *     id: 'loyalty-badge',
 *     priority: 20,
 *     when: () => currentUser.hasLoyaltyProgram
 *   });
 *
 * @example
 *   // With dependencies
 *   patch('Cart', addDiscountDisplay, {
 *     id: 'discount-display',
 *     after: 'loyalty-badge'  // Run after loyalty-badge patch
 *   });
 */
function patch(name, patcher, { priority = 10, id, after, when } = {}) {
  deferredPatches[name] = deferredPatches[name] || [];

  // Remove existing patch with same ID if present
  if (id) {
    deferredPatches[name] = deferredPatches[name].filter(p => p.id !== id);
  }

  deferredPatches[name].push({ patcher, priority, id, after, when });

  // If component already exists, rebuild it
  if (registry._originals[name]) {
    rebuildComponent(name);
  }
}

/**
 * Remove a patch by ID
 * @param {string} name - Component name
 * @param {string} id - Patch ID to remove
 */
function unpatch(name, id) {
  if (!deferredPatches[name]) return;
  deferredPatches[name] = deferredPatches[name].filter(p => p.id !== id);

  // Rebuild if component exists
  if (registry._originals[name]) {
    rebuildComponent(name);
  }
}

/**
 * Get all patch IDs for a component
 * @param {string} name - Component name
 * @returns {string[]} - Array of patch IDs
 */
function listPatches(name) {
  return (deferredPatches[name] || [])
    .filter(p => p.id)
    .map(p => p.id);
}

// ============================================================================
// Method-Level Patching
// ============================================================================

// Store deferred method patches and original methods
const deferredMethodPatches = {};
const originalMethods = {};

/**
 * Apply all method patches for a component
 * @param {string} name - Component name
 */
function applyMethodPatches(name) {
  const Comp = registry._components[name];
  if (!Comp) return;

  const patches = deferredMethodPatches[name];
  if (!patches) return;

  const target = Comp.prototype || Comp;

  for (const methodName of Object.keys(patches)) {
    const methodPatches = patches[methodName];
    if (!methodPatches || methodPatches.length === 0) continue;

    // Store original if not already stored
    const origKey = `${name}.${methodName}`;
    if (!originalMethods[origKey]) {
      originalMethods[origKey] = target[methodName];
    }

    // Sort by priority (lower first)
    const sorted = [...methodPatches].sort((a, b) => a.priority - b.priority);

    // Build the chain: original -> patch1 -> patch2 -> ...
    let current = originalMethods[origKey];
    if (typeof current !== 'function') {
      console.warn(`[fullfinity] Cannot patch '${name}.${methodName}': not a function`);
      continue;
    }

    for (const { handler } of sorted) {
      const prev = current;
      current = function(...args) {
        const _super = (...superArgs) => prev.apply(this, superArgs.length ? superArgs : args);
        return handler.call(this, _super, ...args);
      };
    }

    target[methodName] = current;
  }
}

/**
 * Patch a specific method on a class-based or object component
 * Provides _super pattern for calling the original method.
 * Multiple patches on the same method are applied in priority order.
 * Supports deferred patching if component doesn't exist yet.
 *
 * @param {string} name - Component name
 * @param {string} methodName - Method name to patch
 * @param {Function} handler - Function: (_super, ...args) => result
 * @param {Object} [options] - Options
 * @param {number} [options.priority=10] - Lower priority runs first (closer to original)
 * @param {string} [options.id] - Unique identifier for removal
 *
 * @example
 *   patchMethod('CartWidget', 'computeTotal', function(_super, items) {
 *     const total = _super(items);
 *     return total * 0.9;  // Apply 10% discount
 *   }, { id: 'discount', priority: 10 });
 *
 * @example
 *   // Multiple patches stack - this runs after discount (higher priority)
 *   patchMethod('CartWidget', 'computeTotal', function(_super, items) {
 *     const total = _super(items);
 *     return total + 5;  // Add shipping
 *   }, { id: 'shipping', priority: 20 });
 */
function patchMethod(name, methodName, handler, { priority = 10, id } = {}) {
  // Initialize storage
  if (!deferredMethodPatches[name]) {
    deferredMethodPatches[name] = {};
  }
  if (!deferredMethodPatches[name][methodName]) {
    deferredMethodPatches[name][methodName] = [];
  }

  // Remove existing patch with same ID
  if (id) {
    deferredMethodPatches[name][methodName] = deferredMethodPatches[name][methodName]
      .filter(p => p.id !== id);
  }

  // Add new patch
  deferredMethodPatches[name][methodName].push({ handler, priority, id });

  // Apply if component exists
  if (registry._components[name]) {
    applyMethodPatches(name);
  }
}

/**
 * Remove a method patch by ID
 * @param {string} name - Component name
 * @param {string} methodName - Method name
 * @param {string} id - Patch ID to remove
 */
function unpatchMethod(name, methodName, id) {
  if (!deferredMethodPatches[name]?.[methodName]) return;

  deferredMethodPatches[name][methodName] = deferredMethodPatches[name][methodName]
    .filter(p => p.id !== id);

  // Re-apply remaining patches
  if (registry._components[name]) {
    applyMethodPatches(name);
  }
}

/**
 * List method patch IDs for a component method
 * @param {string} name - Component name
 * @param {string} methodName - Method name
 * @returns {string[]} - Array of patch IDs
 */
function listMethodPatches(name, methodName) {
  return (deferredMethodPatches[name]?.[methodName] || [])
    .filter(p => p.id)
    .map(p => p.id);
}

// ============================================================================
// Event Bus
// ============================================================================

const bus = {
  _listeners: {},

  /**
   * Subscribe to an event
   * @param {string} event - Event name (e.g., 'cart:updated')
   * @param {Function} callback - Function to call when event is emitted
   * @returns {Function} - Unsubscribe function
   */
  on(event, callback) {
    if (!this._listeners[event]) {
      this._listeners[event] = [];
    }
    this._listeners[event].push(callback);

    // Return unsubscribe function
    return () => this.off(event, callback);
  },

  /**
   * Unsubscribe from an event
   * @param {string} event - Event name
   * @param {Function} callback - Callback to remove
   */
  off(event, callback) {
    if (!this._listeners[event]) return;
    this._listeners[event] = this._listeners[event].filter(cb => cb !== callback);
  },

  /**
   * Emit an event
   * @param {string} event - Event name
   * @param {*} [data] - Data to pass to listeners
   */
  emit(event, data) {
    if (!this._listeners[event]) return;
    for (const callback of this._listeners[event]) {
      try {
        callback(data);
      } catch (error) {
        console.error(`[fullfinity] Error in event listener for '${event}':`, error);
      }
    }
  },

  /**
   * Subscribe to an event for a single emission
   * @param {string} event - Event name
   * @param {Function} callback - Function to call once
   */
  once(event, callback) {
    const unsubscribe = this.on(event, (data) => {
      unsubscribe();
      callback(data);
    });
    return unsubscribe;
  }
};

// ============================================================================
// Component Mounting
// ============================================================================

/**
 * Mount a specific component by name to all matching elements
 * @param {string} name - Component name
 */
function mountComponent(name) {
  const Component = registry._components[name];
  if (!Component) return;

  document.querySelectorAll(`[data-component="${name}"]`).forEach(el => {
    // Skip if already mounted
    if (el._mounted) return;

    try {
      const props = JSON.parse(el.dataset.props || '{}');
      // Clear any server-rendered fallback content before mounting Preact
      el.innerHTML = '';
      render(h(Component, props), el);
      el._mounted = true;
    } catch (error) {
      console.error(`[fullfinity] Error mounting component '${name}':`, error);
    }
  });
}

/**
 * Mount all registered components to matching elements
 */
function mountAll() {
  for (const name of Object.keys(registry._components)) {
    mountComponent(name);
  }
}

/**
 * Unmount a component from an element
 * @param {HTMLElement} el - Element to unmount from
 */
function unmount(el) {
  render(null, el);
  el._mounted = false;
}

// ============================================================================
// Auto-mount on DOM ready
// ============================================================================

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', mountAll);
} else {
  // DOM already loaded
  mountAll();
}

// Watch for dynamically added components
const observer = new MutationObserver((mutations) => {
  for (const mutation of mutations) {
    for (const node of mutation.addedNodes) {
      if (node.nodeType === Node.ELEMENT_NODE) {
        // Check if the added node is a component
        if (node.dataset && node.dataset.component) {
          const name = node.dataset.component;
          if (registry._components[name]) {
            mountComponent(name);
          }
        }
        // Check children
        if (node.querySelectorAll) {
          node.querySelectorAll('[data-component]').forEach(el => {
            const name = el.dataset.component;
            if (registry._components[name] && !el._mounted) {
              mountComponent(name);
            }
          });
        }
      }
    }
  }
});

observer.observe(document.body || document.documentElement, {
  childList: true,
  subtree: true
});

// ============================================================================
// Utility: useStore hook
// ============================================================================

/**
 * Hook to access a store and re-render on changes
 * @param {string} name - Store name
 * @returns {Object} - Store object
 */
function useStore(name) {
  const [, forceUpdate] = useState(0);
  const store = registry.store(name);

  useEffect(() => {
    // Listen for store updates
    const unsubscribe = bus.on(`store:${name}:updated`, () => {
      forceUpdate(n => n + 1);
    });
    return unsubscribe;
  }, [name]);

  return store;
}

/**
 * Notify that a store has been updated (triggers re-renders)
 * @param {string} name - Store name
 */
function notifyStore(name) {
  bus.emit(`store:${name}:updated`);
}

// ============================================================================
// Utility: useSlot hook
// ============================================================================

/**
 * Hook to access a slot and re-render when slot contents change
 * @param {string} slotName - Slot name (e.g., 'ProductCard:afterPrice')
 * @returns {Function[]} - Array of component functions in the slot
 */
function useSlot(slotName) {
  const [, forceUpdate] = useState(0);

  useEffect(() => {
    // Listen for slot updates
    const unsubscribe = bus.on(`slot:${slotName}:updated`, () => {
      forceUpdate(n => n + 1);
    });
    return unsubscribe;
  }, [slotName]);

  return registry.getSlot(slotName);
}

// ============================================================================
// Utility: useLifecycle hook
// ============================================================================

/**
 * Hook to register lifecycle callbacks
 * Provides a way to hook into component mount/unmount/update events
 *
 * @param {Object} callbacks - Lifecycle callbacks
 * @param {Function} [callbacks.onMounted] - Called after component mounts
 * @param {Function} [callbacks.onWillUnmount] - Called before component unmounts
 * @param {Function} [callbacks.onUpdated] - Called after each re-render (not first mount)
 *
 * @example
 *   useLifecycle({
 *     onMounted: () => console.log('Component mounted'),
 *     onWillUnmount: () => console.log('Component will unmount'),
 *     onUpdated: () => console.log('Component updated')
 *   });
 */
function useLifecycle({ onMounted, onWillUnmount, onUpdated } = {}) {
  const isMounted = useRef(false);

  useEffect(() => {
    if (!isMounted.current) {
      // First mount
      isMounted.current = true;
      onMounted?.();
    } else {
      // Subsequent updates
      onUpdated?.();
    }

    return () => {
      onWillUnmount?.();
    };
  });
}

/**
 * Notify that a slot has been updated (triggers re-renders for useSlot)
 * @param {string} slotName - Slot name
 */
function notifySlot(slotName) {
  bus.emit(`slot:${slotName}:updated`);
}

// ============================================================================
// API Helper
// ============================================================================

/**
 * API helper for making requests to the backend.
 * Handles authentication via cookies (access_token).
 * Works for both internal and portal users.
 */
const api = {
  /**
   * Fetch a single record by ID
   * @param {string} model - Model name (e.g., 'SaleOrder')
   * @param {number} id - Record ID
   * @param {Object} [options] - Options
   * @param {string[]} [options.fields] - Fields to fetch
   * @returns {Promise<Object>} - Record data
   */
  async fetch(model, id, { fields = [] } = {}) {
    const res = await fetch(`/api/fetch/${model}/${id}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ fields }),
    });
    if (!res.ok) {
      const error = await res.json().catch(() => ({ detail: 'Request failed' }));
      throw new Error(error.detail || error.error || 'Request failed');
    }
    return res.json();
  },

  /**
   * Query records with filtering, pagination, etc.
   * @param {string} model - Model name
   * @param {Object} [options] - Query options
   * @param {string} [options.filter] - Q filter string (e.g., "Q(state='draft')")
   * @param {string[]} [options.fields] - Fields to fetch
   * @param {number} [options.limit] - Max records to return
   * @param {number} [options.offset] - Records to skip
   * @param {string} [options.order] - Order by (e.g., "name ASC")
   * @returns {Promise<Object>} - { records: [...], total: number }
   */
  async query(model, { filter = '', fields = [], limit, offset, order } = {}) {
    const res = await fetch(`/api/query/${model}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        filter_str: filter,
        fields,
        limit,
        offset,
        order_by: order,
      }),
    });
    if (!res.ok) {
      const error = await res.json().catch(() => ({ detail: 'Request failed' }));
      throw new Error(error.detail || error.error || 'Request failed');
    }
    return res.json();
  },

  /**
   * Execute a method/action on a model
   * @param {string} model - Model name
   * @param {string} method - Method name to call
   * @param {Object} [params] - Parameters to pass
   * @param {number[]} [params.ids] - Record IDs to act on
   * @param {Object} [params.args] - Additional arguments
   * @returns {Promise<*>} - Method result
   */
  async execute(model, method, { ids = [], args = {} } = {}) {
    const res = await fetch(`/api/execute/${model}/${method}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ids, ...args }),
    });
    if (!res.ok) {
      const error = await res.json().catch(() => ({ detail: 'Request failed' }));
      throw new Error(error.detail || error.error || 'Request failed');
    }
    return res.json();
  },

  /**
   * Delete a record by ID
   * @param {string} model - Model name
   * @param {number} id - Record ID to delete
   * @returns {Promise<void>}
   */
  async delete(model, id) {
    const res = await fetch(`/api/delete/${model}/${id}`, {
      method: 'DELETE',
      headers: { 'Content-Type': 'application/json' },
    });
    if (!res.ok) {
      const error = await res.json().catch(() => ({ detail: 'Request failed' }));
      throw new Error(error.detail || error.error || 'Request failed');
    }
  },
};

// ============================================================================
// Toast Notifications
// ============================================================================

const toast = {
  _container: null,
  _styleInjected: false,

  /**
   * Get or create the toast container
   */
  _getContainer() {
    if (!this._container) {
      this._container = document.createElement('div');
      this._container.id = 'fullfinity-toast-container';
      document.body.appendChild(this._container);
    }
    if (!this._styleInjected) {
      this._injectStyles();
      this._styleInjected = true;
    }
    return this._container;
  },

  /**
   * Inject toast styles
   */
  _injectStyles() {
    const style = document.createElement('style');
    style.textContent = `
      #fullfinity-toast-container {
        position: fixed;
        top: 1rem;
        right: 1rem;
        z-index: 10000;
        display: flex;
        flex-direction: column;
        gap: 0.5rem;
        pointer-events: none;
      }
      .ff-toast {
        display: flex;
        align-items: flex-start;
        gap: 0.75rem;
        padding: 0.875rem 1rem;
        border-radius: 8px;
        box-shadow: 0 4px 12px rgba(0,0,0,0.15);
        font-size: 0.875rem;
        line-height: 1.4;
        max-width: 360px;
        pointer-events: auto;
        animation: ff-toast-in 0.2s ease-out;
        background: #fff;
        border: 1px solid #e5e7eb;
      }
      .ff-toast.ff-toast-out {
        animation: ff-toast-out 0.15s ease-in forwards;
      }
      .ff-toast-icon {
        flex-shrink: 0;
        width: 20px;
        height: 20px;
        display: flex;
        align-items: center;
        justify-content: center;
        font-size: 1rem;
      }
      .ff-toast-content {
        flex: 1;
        min-width: 0;
      }
      .ff-toast-title {
        font-weight: 600;
        margin-bottom: 0.125rem;
      }
      .ff-toast-message {
        color: #6b7280;
      }
      .ff-toast-close {
        flex-shrink: 0;
        background: none;
        border: none;
        padding: 0;
        cursor: pointer;
        color: #9ca3af;
        font-size: 1.25rem;
        line-height: 1;
      }
      .ff-toast-close:hover {
        color: #6b7280;
      }
      .ff-toast-success { border-left: 4px solid #10b981; }
      .ff-toast-success .ff-toast-icon { color: #10b981; }
      .ff-toast-error { border-left: 4px solid #ef4444; }
      .ff-toast-error .ff-toast-icon { color: #ef4444; }
      .ff-toast-warning { border-left: 4px solid #f59e0b; }
      .ff-toast-warning .ff-toast-icon { color: #f59e0b; }
      .ff-toast-info { border-left: 4px solid #3b82f6; }
      .ff-toast-info .ff-toast-icon { color: #3b82f6; }
      @keyframes ff-toast-in {
        from { opacity: 0; transform: translateX(100%); }
        to { opacity: 1; transform: translateX(0); }
      }
      @keyframes ff-toast-out {
        from { opacity: 1; transform: translateX(0); }
        to { opacity: 0; transform: translateX(100%); }
      }
    `;
    document.head.appendChild(style);
  },

  /**
   * Show a toast notification
   * @param {Object} options - Toast options
   * @param {string} options.type - 'success' | 'error' | 'warning' | 'info'
   * @param {string} [options.title] - Toast title
   * @param {string} options.message - Toast message
   * @param {number} [options.duration=4000] - Auto-dismiss duration (0 to disable)
   */
  show({ type = 'info', title, message, duration = 4000 }) {
    const container = this._getContainer();
    const icons = {
      success: '<i class="bi bi-check-circle-fill"></i>',
      error: '<i class="bi bi-x-circle-fill"></i>',
      warning: '<i class="bi bi-exclamation-triangle-fill"></i>',
      info: '<i class="bi bi-info-circle-fill"></i>'
    };

    const toastEl = document.createElement('div');
    toastEl.className = `ff-toast ff-toast-${type}`;
    toastEl.innerHTML = `
      <span class="ff-toast-icon">${icons[type] || icons.info}</span>
      <div class="ff-toast-content">
        ${title ? `<div class="ff-toast-title">${title}</div>` : ''}
        <div class="ff-toast-message">${message}</div>
      </div>
      <button class="ff-toast-close" aria-label="Close">&times;</button>
    `;

    const close = () => {
      toastEl.classList.add('ff-toast-out');
      setTimeout(() => toastEl.remove(), 150);
    };

    toastEl.querySelector('.ff-toast-close').addEventListener('click', close);
    container.appendChild(toastEl);

    if (duration > 0) {
      setTimeout(close, duration);
    }

    return { close };
  },

  /**
   * Show a success toast
   * @param {string} message - Toast message
   * @param {string} [title] - Toast title
   */
  success(message, title) {
    return this.show({ type: 'success', title, message });
  },

  /**
   * Show an error toast
   * @param {string} message - Toast message
   * @param {string} [title] - Toast title
   */
  error(message, title) {
    return this.show({ type: 'error', title, message, duration: 6000 });
  },

  /**
   * Show a warning toast
   * @param {string} message - Toast message
   * @param {string} [title] - Toast title
   */
  warning(message, title) {
    return this.show({ type: 'warning', title, message });
  },

  /**
   * Show an info toast
   * @param {string} message - Toast message
   * @param {string} [title] - Toast title
   */
  info(message, title) {
    return this.show({ type: 'info', title, message });
  }
};

// ============================================================================
// URL notification handler (for post-redirect toasts)
// Format: ?notify_title=...&notify_message=...&notify_color=green
// ============================================================================

(function handleUrlNotifications() {
  const params = new URLSearchParams(window.location.search);
  const title = params.get('notify_title');
  const message = params.get('notify_message');

  if (title || message) {
    const colorToType = { green: 'success', red: 'error', orange: 'warning' };
    const type = colorToType[params.get('notify_color')] || 'info';

    toast.show({ type, title: title || '', message: message || '' });

    // Clean URL
    params.delete('notify_title');
    params.delete('notify_message');
    params.delete('notify_color');
    const newSearch = params.toString();
    const newUrl = window.location.pathname + (newSearch ? `?${newSearch}` : '');
    window.history.replaceState({}, '', newUrl);
  }
})();

// ============================================================================
// Exports
// ============================================================================

// Make everything available globally
window.fullfinity = {
  // Core
  registry,
  patch,
  unpatch,
  patchMethod,
  unpatchMethod,
  listPatches,
  listMethodPatches,
  bus,
  api,
  toast,

  // Mounting
  mountAll,
  mountComponent,
  unmount,

  // Preact
  h,
  html,
  render,

  // Hooks
  useState,
  useEffect,
  useRef,
  useCallback,
  useMemo,
  useStore,
  useSlot,
  useLifecycle,

  // Signals
  signal,
  computed,
  effect,

  // Store/Slot utilities
  notifyStore,
  notifySlot
};

// Also export individually for ES module imports
export {
  registry,
  patch,
  unpatch,
  patchMethod,
  unpatchMethod,
  listPatches,
  listMethodPatches,
  bus,
  api,
  toast,
  mountAll,
  mountComponent,
  unmount,
  h,
  html,
  render,
  useState,
  useEffect,
  useRef,
  useCallback,
  useMemo,
  useStore,
  useSlot,
  useLifecycle,
  signal,
  computed,
  effect,
  notifyStore,
  notifySlot
};
