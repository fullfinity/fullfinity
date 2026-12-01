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
      // Mark the node hydrated so the CSS boot spinner ([data-component]:empty)
      // stops matching — a headless island (renders null, e.g. a WebSocket owner)
      // leaves the node empty AFTER hydrating and would otherwise spin forever.
      el.setAttribute('data-hydrated', '');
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
  el.removeAttribute('data-hydrated');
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
  // The latest onWillUnmount, so the unmount effect below (registered once)
  // calls the callback from the final render, not the first one.
  const willUnmount = useRef(onWillUnmount);
  willUnmount.current = onWillUnmount;

  useEffect(() => {
    if (!isMounted.current) {
      // First mount
      isMounted.current = true;
      onMounted?.();
    } else {
      // Subsequent updates
      onUpdated?.();
    }
  });

  // Unmount only. A cleanup returned from the per-render effect above would
  // run before every re-render as well, not just when the component is removed.
  useEffect(() => () => willUnmount.current?.(), []);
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
   * Low-level JSON request primitive. Every helper below is built on this, and
   * feature code should call it directly for bespoke, access-controlled routes
   * (`/help/...`, `/shop/api/...`, `/blog/...`) — do NOT hand-roll `fetch()`.
   *
   * It sets JSON headers, serializes the body, unwraps the framework's error
   * envelope into a thrown `Error`, and returns the parsed JSON (or `null` for an
   * empty/204 response). Any extra fetch option (`credentials`, `signal`, ...) is
   * passed straight through — e.g. `{ credentials: 'omit' }` for public routes.
   *
   * @param {string} path - Request URL/path
   * @param {Object} [options] - { method, body, headers, ...fetchOptions }
   * @param {string} [options.method='GET'] - HTTP method
   * @param {Object|string} [options.body] - Request body (objects are JSON-encoded)
   * @param {Object} [options.headers] - Extra headers
   * @returns {Promise<*>} - Parsed JSON response, or null if the body is empty
   */
  async request(path, { method = 'GET', body, headers, ...fetchOptions } = {}) {
    const opts = { method, headers: { ...headers }, ...fetchOptions };
    if (body !== undefined) {
      opts.body = typeof body === 'string' ? body : JSON.stringify(body);
      if (!opts.headers['Content-Type']) opts.headers['Content-Type'] = 'application/json';
    }
    const res = await fetch(path, opts);
    if (!res.ok) {
      const e = await res.json().catch(() => ({}));
      // Most specific first. The engine's error envelope is
      // `{error: "<category>", details: "<what actually happened>"}` — `error` is a LABEL
      // ("Error", "Validation Error", "Access Denied"), not the message. Reading it before
      // `details` threw away every user-facing sentence the server wrote: a refused
      // add-to-cart surfaced as a toast saying only "Error", while the real reason ("The
      // sport lid has no flat face, so it cannot be engraved") sat unread in `details`.
      // Module routes instead put their sentence directly in `error` and send no `details`,
      // so checking `details` first is correct for both shapes.
      throw new Error(e.detail || e.details || e.error || e.message || 'Request failed');
    }
    if (res.status === 204) return null;
    const text = await res.text();
    return text ? JSON.parse(text) : null;
  },

  /**
   * Fetch a single record by ID
   * @param {string} model - Model name (e.g., 'SaleOrder')
   * @param {number} id - Record ID
   * @param {Object} [options] - Options
   * @param {string[]} [options.fields] - Fields to fetch
   * @returns {Promise<Object>} - Record data
   */
  fetch(model, id, { fields = [] } = {}) {
    return api.request(`/api/fetch/${model}/${id}`, { method: 'POST', body: { fields } });
  },

  /**
   * Query records with filtering, pagination, etc.
   * @param {string} model - Model name
   * @param {Object} [options] - Query options
   * @param {string} [options.filter] - Q filter string (e.g., "Q(state='draft')")
   * @param {string[]} [options.fields] - Fields to fetch
   * @param {number} [options.limit] - Max records to return
   * @param {number} [options.offset] - Records to skip
   * @param {string|string[]} [options.order] - Order by: "name ASC", or a list of such terms
   * @returns {Promise<Object>} - { records: [...], total: number }
   */
  query(model, { filter = '', fields = [], limit, offset, order } = {}) {
    return api.request(`/api/query/${model}`, {
      method: 'POST',
      // The endpoint takes a LIST of order terms; a single "name ASC" string (the documented
      // form) was sent as-is and rejected with a 500.
      body: {
        filter_str: filter, fields, limit, offset,
        order_by: order ? (Array.isArray(order) ? order : [order]) : undefined,
      },
    });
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
  execute(model, method, { ids = [], args = {} } = {}) {
    // The endpoint reads a method's keyword arguments from `request_body`. They used to be
    // spread beside `ids`, where it never looks — so every argument was dropped in silence
    // and the method ran with its defaults (or failed on a missing one).
    return api.request(`/api/execute/${model}/${method}`, {
      method: 'POST',
      body: { ids, request_body: args },
    });
  },

  /**
   * Create a new record
   * @param {string} model - Model name
   * @param {Object} data - Field values for the new record
   * @param {Object} [options] - Options
   * @param {Object} [options.ctx] - Context to apply to the create
   * @param {string[]} [options.fields] - Fields to return on the created record
   * @returns {Promise<Object>} - Created record data
   */
  create(model, data, { ctx, fields } = {}) {
    const body = { ...data };
    if (ctx) body._ctx = ctx;
    if (fields) body._fields = fields;
    return api.request(`/api/create/${model}`, { method: 'POST', body });
  },

  /**
   * Update an existing record by ID
   * @param {string} model - Model name
   * @param {number} id - Record ID to update
   * @param {Object} data - Field values to change
   * @param {Object} [options] - Options
   * @param {Object} [options.ctx] - Context to apply to the update
   * @param {string[]} [options.fields] - Fields to return on the updated record
   * @returns {Promise<Object>} - Updated record data
   */
  update(model, id, data, { ctx, fields } = {}) {
    const body = { ...data };
    if (ctx) body._ctx = ctx;
    if (fields) body._fields = fields;
    return api.request(`/api/update/${model}/${id}`, { method: 'PUT', body });
  },

  /**
   * Delete a record by ID
   * @param {string} model - Model name
   * @param {number} id - Record ID to delete
   * @returns {Promise<void>}
   */
  delete(model, id) {
    return api.request(`/api/delete/${model}/${id}`, { method: 'DELETE' });
  },
};

// ============================================================================
// Images
// ============================================================================

/**
 * Renditions the filestore will derive, smallest first. Pinned to IMAGE_SIZES on the
 * server by core/tests/test_attachment.py.
 */
const IMAGE_SIZES = [32, 64, 128, 256, 512, 1024, 2048];

/**
 * The rendition that serves a request for `size` pixels: the smallest one at least that
 * large (300 → 512). null — the original — for no size or one above the largest rendition.
 * A size between renditions used to be served the full-resolution original.
 */
function renditionSize(size) {
  if (!size) return null;
  return IMAGE_SIZES.find((s) => s >= Number(size)) ?? null;
}

/**
 * URL for a public attachment's image, optionally a downscaled rendition.
 *
 * `size` is the longest edge in PIXELS, not a CSS width — pass the size you want
 * DELIVERED, so a 64px thumbnail on a 2x screen asks for 128; the next rendition up serves
 * it. Omit it for the source image. An id that is already a URL string is passed through, so a caller holding a
 * pre-resolved URL can use the same helper.
 *
 * Islands must use this rather than building `/filestore/view/<id>` by hand: that is
 * what left a 44px cart thumbnail downloading a 2000px product photo.
 */
function imageUrl(attachmentId, size = null) {
  if (!attachmentId) return '';
  const raw = String(attachmentId);
  const isUrl = raw.includes('/') || raw.includes(':');
  // Only a filestore URL has renditions; an external, /static/ or data: address is left as is.
  if (isUrl && !raw.includes('/filestore/')) return raw;
  const base = isUrl ? raw : `/filestore/view/${raw}`;
  const rendition = renditionSize(size);
  if (!rendition) return base;
  return `${base}${base.includes('?') ? '&' : '?'}s=${rendition}`;
}

/**
 * A `srcset` naming one candidate per size, for the browser to pick by viewport and DPR.
 * Always pair it with a `sizes` attribute — without one the browser assumes the image
 * fills the viewport and takes the largest candidate every time.
 */
function imageSrcset(attachmentId, ...sizes) {
  if (!attachmentId) return '';
  // An address outside the filestore has no renditions: no candidates, the plain src is used.
  const raw = String(attachmentId);
  if ((raw.includes('/') || raw.includes(':')) && !raw.includes('/filestore/')) return '';
  // Each size named by the rendition that serves it, once, so `w` is the width delivered.
  const widths = [...new Set(sizes.map((s) => renditionSize(s) ?? Number(s)))].sort((a, b) => a - b);
  return widths.map((w) => `${imageUrl(attachmentId, w)} ${w}w`).join(', ');
}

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
      /* One toast, five intents — the same card the backend app renders.
         Colour and icon are chosen by intent and nothing else, so a success toast on
         the storefront and a success toast in the admin app are the same object. The
         accent hues are the backend app's own resolved palette, measured from it rather
         than eyeballed, so the two surfaces are literally the same colour. The CARD reads
         from the active website theme (--theme-surface / --theme-text / --theme-border),
         which is what makes it correct on a dark theme instead of a white slab. */
      #fullfinity-toast-container {
        --ff-toast-success: #40c057;
        --ff-toast-error: #fa5252;
        --ff-toast-warning: #fd7e14;
        --ff-toast-info: #228be6;
        --ff-toast-neutral: #868e96;

        position: fixed;
        top: 1rem;
        /* Logical, so an RTL page stacks them in its own top corner. */
        inset-inline-end: 1rem;
        z-index: 10000;
        display: flex;
        flex-direction: column;
        align-items: flex-end;
        gap: 0.5rem;
        pointer-events: none;
      }
      /* Keyed to the PAGE's scheme (data-theme, set by the base web template), never the OS's:
         a light site must not get dark-mode toasts because the visitor's computer is dark. */
      :root[data-theme="dark"] #fullfinity-toast-container {
        --ff-toast-success: #2f9e44;
        --ff-toast-error: #e03131;
        --ff-toast-warning: #e8590c;
        --ff-toast-info: #1971c2;
        --ff-toast-neutral: #ffffff;
      }
      .ff-toast {
        display: flex;
        align-items: flex-start;
        gap: 0.75rem;
        padding: 0.75rem 0.75rem 0.75rem 1rem;
        border-radius: 4px;
        box-shadow: 0 4px 6px -1px rgba(0,0,0,0.1), 0 2px 4px -2px rgba(0,0,0,0.1);
        font-size: 0.875rem;
        line-height: 1.4;
        max-width: 360px;
        pointer-events: auto;
        animation: ff-toast-in 0.2s ease-out;
        position: relative;
        overflow: hidden;
        background: var(--theme-surface, #fff);
        color: var(--theme-text, #1a1a1a);
        border: 1px solid var(--theme-border, #dee2e6);
      }
      /* The accent: flush to the leading edge, full height, always present. */
      .ff-toast::before {
        content: '';
        position: absolute;
        inset-inline-start: 0;
        top: 0;
        bottom: 0;
        width: 3px;
        background: var(--ff-toast-accent);
      }
      .ff-toast.ff-toast-out {
        animation: ff-toast-out 0.15s ease-in forwards;
      }
      .ff-toast-icon {
        flex-shrink: 0;
        width: 18px;
        height: 18px;
        display: flex;
        align-items: center;
        justify-content: center;
        font-size: 1rem;
        color: var(--ff-toast-accent);
      }
      .ff-toast-content {
        flex: 1;
        min-width: 0;
      }
      .ff-toast-title {
        font-weight: 600;
        margin-bottom: 0.125rem;
      }
      /* Supporting copy only when there's a title above it to support. */
      .ff-toast-title ~ .ff-toast-message {
        color: var(--theme-text-muted, #6b7280);
      }
      .ff-toast-close {
        flex-shrink: 0;
        background: none;
        border: none;
        padding: 0;
        cursor: pointer;
        color: var(--theme-text-muted, #9ca3af);
        font-size: 1.25rem;
        line-height: 1;
      }
      .ff-toast-close:hover {
        color: var(--theme-text, #6b7280);
      }
      .ff-toast-success { --ff-toast-accent: var(--ff-toast-success); }
      .ff-toast-error   { --ff-toast-accent: var(--ff-toast-error); }
      .ff-toast-warning { --ff-toast-accent: var(--ff-toast-warning); }
      .ff-toast-info    { --ff-toast-accent: var(--ff-toast-info); }
      .ff-toast-neutral { --ff-toast-accent: var(--ff-toast-neutral); }
      @keyframes ff-toast-in {
        from { opacity: 0; transform: translateY(-0.5rem); }
        to { opacity: 1; transform: translateY(0); }
      }
      @keyframes ff-toast-out {
        from { opacity: 1; transform: translateY(0); }
        to { opacity: 0; transform: translateY(-0.5rem); }
      }
    `;
    document.head.appendChild(style);
  },

  /**
   * The five intents, and the entire visual vocabulary of a toast. A caller picks an
   * intent; the icon and how long it stays are decided here, once, exactly as they are
   * for the backend app — so the same kind of event never looks like two products.
   */
  _intents: {
    success: { icon: 'bi-check-circle-fill', duration: 4000 },
    error: { icon: 'bi-x-circle-fill', duration: 8000 },
    warning: { icon: 'bi-exclamation-triangle-fill', duration: 6000 },
    info: { icon: 'bi-info-circle-fill', duration: 5000 },
    neutral: { icon: 'bi-info-circle-fill', duration: 4000 },
  },

  /**
   * Show a toast notification
   * @param {Object} options - Toast options
   * @param {string} options.type - 'success' | 'error' | 'warning' | 'info' | 'neutral'
   * @param {string} [options.title] - Toast title
   * @param {string} options.message - Toast message
   * @param {number} [options.duration] - Override the intent's duration (0 to disable)
   */
  show({ type = 'info', title, message, duration }) {
    const container = this._getContainer();
    const intent = this._intents[type] || this._intents.info;
    const kind = this._intents[type] ? type : 'info';
    const life = duration === undefined ? intent.duration : duration;

    const toastEl = document.createElement('div');
    toastEl.className = `ff-toast ff-toast-${kind}`;
    toastEl.innerHTML = `
      <span class="ff-toast-icon"><i class="bi ${intent.icon}"></i></span>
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

    if (life > 0) {
      setTimeout(close, life);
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
    return this.show({ type: 'error', title, message });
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
  },

  /**
   * Show a neutral toast — an acknowledgement with nothing to report.
   * @param {string} message - Toast message
   * @param {string} [title] - Toast title
   */
  neutral(message, title) {
    return this.show({ type: 'neutral', title, message });
  }
};

// ============================================================================
// PinInput — one box per character, for short codes (2FA, OTP, invite PINs)
// ============================================================================
// A fixed-length code is not free text, and typing it into a single box gives the
// user no idea how many characters are expected or how far along they are. This
// renders one box per character with the behaviour people expect: auto-advance,
// backspace steps back, arrows navigate, and pasting (or a browser/iOS one-time-code
// autofill, which arrives as one long string in whichever box has focus) spreads the
// whole code across the boxes.
//
//   html`<${PinInput} length=${6} value=${code} onInput=${setCode}
//                     onComplete=${submit} label="Verification code" />`
//
// Controlled: `value` is the whole string, `onInput(next)` fires on every change and
// `onComplete(next)` once it reaches `length`. Digits are the default (`type="number"`
// → numeric keypad on mobile); pass `type="alphanumeric"` for letters too. The boxes
// stay left-to-right under RTL — a code is read in the order it was issued.
function PinInput({
  length = 6,
  value = '',
  onInput,
  onComplete,
  type = 'number',
  autoFocus = true,
  disabled = false,
  label,
  id,
  ariaLabel,
}) {
  const inputs = useRef([]);
  const [focused, setFocused] = useState(-1);

  const clean = (raw) => {
    const chars = String(raw || '').replace(type === 'number' ? /[^0-9]/g : /[^0-9a-zA-Z]/g, '');
    return chars.slice(0, length);
  };

  useEffect(() => {
    if (autoFocus && inputs.current[0]) inputs.current[0].focus();
  }, []);

  function focusBox(index) {
    const box = inputs.current[Math.max(0, Math.min(length - 1, index))];
    if (box) {
      box.focus();
      box.select();
    }
  }

  // One entry point for every way characters arrive (typing, paste, autofill): splice
  // what was entered in at `index` and move focus to the first still-empty box.
  function commit(index, entered) {
    const chars = clean(entered);
    const current = clean(value).split('');
    if (!chars) {
      // A cleared box — blank it without disturbing the rest.
      current[index] = '';
      const next = current.join('').slice(0, length);
      if (onInput) onInput(next);
      return;
    }
    for (let i = 0; i < chars.length && index + i < length; i++) {
      current[index + i] = chars[i];
    }
    const next = current.join('').slice(0, length);
    if (onInput) onInput(next);
    focusBox(index + chars.length);
    if (next.length === length && onComplete) onComplete(next);
  }

  function onKeyDown(e, index) {
    if (e.key === 'Backspace' && !e.target.value && index > 0) {
      // Deleting an empty box removes the previous character, the way one long
      // input would behave.
      e.preventDefault();
      const current = clean(value).split('');
      current[index - 1] = '';
      if (onInput) onInput(current.join(''));
      focusBox(index - 1);
    } else if (e.key === 'ArrowLeft' && index > 0) {
      e.preventDefault();
      focusBox(index - 1);
    } else if (e.key === 'ArrowRight' && index < length - 1) {
      e.preventDefault();
      focusBox(index + 1);
    }
  }

  const chars = clean(value).split('');
  const boxStyle = (index) => `
    width: 40px;
    height: 44px;
    padding: 0;
    text-align: center;
    font-size: 18px;
    font-weight: 500;
    font-variant-numeric: tabular-nums;
    border: 1px solid ${focused === index ? 'var(--theme-primary, #1a1a1a)' : 'var(--theme-border, #dee2e6)'};
    border-radius: 6px;
    background: var(--theme-surface, #fff);
    color: var(--theme-text, #212529);
    outline: none;
    ${focused === index ? 'box-shadow: 0 0 0 3px rgba(26, 26, 26, 0.1);' : ''}
    ${disabled ? 'opacity: 0.6; cursor: not-allowed;' : ''}
    transition: border-color 0.15s ease, box-shadow 0.15s ease;
  `;

  return html`
    <div>
      ${label && html`<label for=${id ? `${id}-0` : undefined} style="display:block;font-size:13px;font-weight:500;margin-bottom:6px;color:var(--theme-text,#212529);">${label}</label>`}
      <div style="display:flex;gap:8px;direction:ltr;" role="group" aria-label=${ariaLabel || label || undefined}>
        ${Array.from({ length }, (_, index) => html`
          <input
            key=${index}
            id=${id ? `${id}-${index}` : undefined}
            ref=${(el) => { inputs.current[index] = el; }}
            type="text"
            inputmode=${type === 'number' ? 'numeric' : 'text'}
            autocomplete="one-time-code"
            aria-label=${`${ariaLabel || label || 'Code'} ${index + 1}`}
            maxlength=${length}
            disabled=${disabled}
            style=${boxStyle(index)}
            value=${chars[index] || ''}
            onInput=${(e) => {
              // Typing into a box that already holds a character appends rather than
              // replaces (the caret sits after it), so drop the character that was
              // already there and keep what was just typed. Pastes never reach here.
              const raw = e.target.value;
              const prev = chars[index] || '';
              commit(index, prev && raw.length > 1 ? raw.replace(prev, '') : raw);
            }}
            onKeyDown=${(e) => onKeyDown(e, index)}
            onFocus=${(e) => { setFocused(index); e.target.select(); }}
            onBlur=${() => setFocused(-1)}
            onPaste=${(e) => {
              e.preventDefault();
              commit(index, (e.clipboardData || window.clipboardData).getData('text'));
            }}
          />
        `)}
      </div>
    </div>
  `;
}

// ============================================================================
// URL notification handler (for post-redirect toasts)
// Format: ?notify_title=...&notify_message=...&notify_color=green
// ============================================================================

(function handleUrlNotifications() {
  const params = new URLSearchParams(window.location.search);
  const title = params.get('notify_title');
  const message = params.get('notify_message');

  if (title || message) {
    // The backend names a colour (green / orange / red / blue); map the near-synonyms
    // too, so an older link or a third-party module still lands on a real intent.
    const colorToType = {
      green: 'success', teal: 'success',
      red: 'error',
      orange: 'warning', yellow: 'warning',
      blue: 'info',
      gray: 'neutral', grey: 'neutral',
    };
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
// i18n — translate island strings using the page's translation dict
// ============================================================================
// The server injects window.__ffTranslations (English source -> translated text)
// once per public page. Islands call window.fullfinity.t('English text', params)
// exactly like the backend t(): the English string IS the key, and {name}-style
// placeholders are interpolated. Falls back to the English text when there is no
// translation (or no dict), so it is always safe to call.
function t(source, params) {
  const dict = (typeof window !== "undefined" && window.__ffTranslations) || {};
  let out = (source in dict ? dict[source] : source) || source;
  if (params) {
    for (const key in params) {
      out = out.split("{" + key + "}").join(String(params[key]));
    }
  }
  return out;
}

// ============================================================================
// Money — the island twin of the server's `|money` filter
// ============================================================================
// Two owners, one property each. The CURRENCY (the `currency_display_dict` the routes send:
// {symbol, position, rounding}) owns its symbol, the side it sits on, and its decimal places.
// The READER owns the punctuation: the page's number locale (window.__ffNumberLocale, the
// same `_locale` the server's own `|money` read when it rendered this page), so a figure an
// island redraws reads exactly like the server-rendered one beside it. A negative amount
// leads with its sign (-$1.50). Pinned to the server by core/tests/money_format_cases.json.
const DEFAULT_NUMBER_LOCALE = { decimal_separator: ".", thousands_separator: ",", grouping: "3" };

function groupDigits(digits, separator, grouping) {
  if (!separator) return digits;
  const sizes = String(grouping || "3").split(";")
    .map((size) => parseInt(size, 10))
    .filter((size) => Number.isFinite(size) && size > 0);
  if (!sizes.length) sizes.push(3);
  let head = digits;
  const groups = [];
  for (let i = 0; head.length > sizes[Math.min(i, sizes.length - 1)]; i += 1) {
    const size = sizes[Math.min(i, sizes.length - 1)];
    groups.unshift(head.slice(-size));
    head = head.slice(0, -size);
  }
  groups.unshift(head);
  return groups.join(separator);
}

function numberLocale() {
  const page = (typeof window !== "undefined" && window.__ffNumberLocale) || {};
  return {
    decimal_separator: page.decimal_separator || DEFAULT_NUMBER_LOCALE.decimal_separator,
    thousands_separator: page.thousands_separator || DEFAULT_NUMBER_LOCALE.thousands_separator,
    grouping: page.grouping || DEFAULT_NUMBER_LOCALE.grouping,
  };
}

function formatMoney(amount, currency, { showSymbol = true, locale = null } = {}) {
  // A bare symbol string is accepted for an older mount point that only ever had one.
  const c = typeof currency === "string" ? { symbol: currency } : (currency || {});
  const loc = locale || numberLocale();
  const value = Number(amount) || 0;
  const rounding = Number(c.rounding) || 0.01;
  const decimals = rounding >= 1 ? 0 : Math.max(0, Math.round(-Math.log10(rounding)));
  const [whole, fraction] = Math.abs(value).toFixed(decimals).split(".");
  const grouped = groupDigits(whole, loc.thousands_separator, loc.grouping);
  const text = fraction ? `${grouped}${loc.decimal_separator}${fraction}` : grouped;
  const sign = value < 0 && /[1-9]/.test(text) ? "-" : "";
  const symbol = c.symbol || "";
  if (!showSymbol || !symbol) return `${sign}${text}`;
  return c.position === "After" ? `${sign}${text} ${symbol}` : `${sign}${symbol}${text}`;
}

// ============================================================================
// Bottom chrome
//
// More than one thing wants the bottom edge of a page: a store's sticky buy bar, the admin
// toolbar an internal user sees, the live-chat launcher floating above them. Each is fixed
// and knows nothing about the others, so on a phone — where a bar spans nearly the full
// width — they claim the same pixels and whichever paints last hides the rest.
//
// So the framework STACKS them. A claimant registers the element it pins down there with an
// `order` (lower sits closer to the edge); the framework gives each one the offset it should
// sit at as `--ff-chrome-offset` on that element, and publishes the total height of the stack
// as `--ff-bottom-chrome` on the root. Two contracts, for two different jobs:
//
//   a bar IN the stack       bottom: var(--ff-chrome-offset, 0px)
//   anything floating ABOVE  bottom: calc(1rem + var(--ff-bottom-chrome, 0px))
//
// The page itself gets room to scroll past the stack: a spacer of the stack's height at the end
// of <body>, so nothing on the page is left permanently under a bar.
//
// Summed, not "tallest wins": these bars do not overlap once they are stacked, so the space
// consumed is their total. (Tallest was the first cut of this, and it left an admin toolbar
// sitting exactly on top of a store's buy bar — both correctly reported, both at the edge.)
// Both properties are REMOVED when nothing is claimed, so a page with no bottom chrome — and
// any external embed, which never loads this file — takes the 0px fallback, never a stale
// number. Write the fallback on every read.
// ============================================================================

const bottomChrome = (() => {
  const claims = new Map();          // element -> { order }
  let observer = null;

  function measure() {
    const live = [];
    for (const [el, meta] of claims) {
      // A claimant removed from the DOM without releasing would otherwise hold the stack open.
      if (!el.isConnected) { claims.delete(el); continue; }
      const cs = getComputedStyle(el);
      // A hidden bar keeps its claim but takes no space — a bar that shows and hides with
      // scroll should not have to re-register on every toggle.
      if (cs.display === 'none' || cs.visibility === 'hidden') { el.style.removeProperty('--ff-chrome-offset'); continue; }
      live.push({ el, order: meta.order, height: Math.round(el.getBoundingClientRect().height) });
    }
    live.sort((a, b) => a.order - b.order);

    let offset = 0;
    for (const item of live) {
      item.el.style.setProperty('--ff-chrome-offset', `${offset}px`);
      offset += item.height;
    }
    const root = document.documentElement;
    if (offset > 0) root.style.setProperty('--ff-bottom-chrome', `${offset}px`);
    else root.style.removeProperty('--ff-bottom-chrome');
    reserve(offset);
  }
  // The stack covers the last `offset` pixels of the viewport, so the page must be able to
  // scroll that far past its own end — otherwise the footer's last line (the copyright and its
  // legal links) sits under the bar forever. A spacer at the end of <body>, not padding: a
  // theme's own body padding is the theme's, and overwriting it would move every page.
  function reserve(offset) {
    if (typeof document === 'undefined' || !document.body) return;
    let spacer = document.getElementById('ff-bottom-chrome-spacer');
    if (offset <= 0) { if (spacer) spacer.remove(); return; }
    if (!spacer) {
      spacer = document.createElement('div');
      spacer.id = 'ff-bottom-chrome-spacer';
      spacer.setAttribute('aria-hidden', 'true');
      document.body.appendChild(spacer);
    }
    spacer.style.height = `${offset}px`;
  }

  // `order`: lower sits closer to the screen edge. A customer-facing action (a buy bar) takes
  // the edge and the thumb reach; chrome for internal users stacks above it.
  // Returns its own release function, so a caller can hand it straight back from an effect.
  function claim(el, { order = 0 } = {}) {
    if (!el) return () => {};
    claims.set(el, { order });
    if (!observer && typeof ResizeObserver !== 'undefined') observer = new ResizeObserver(measure);
    if (observer) observer.observe(el);
    measure();
    return () => release(el);
  }

  function release(el) {
    if (!el) return;
    claims.delete(el);
    el.style.removeProperty('--ff-chrome-offset');
    if (observer) observer.unobserve(el);
    measure();
  }

  if (typeof window !== 'undefined') window.addEventListener('resize', measure);

  return { claim, release, measure };
})();

// ============================================================================
// Reader's time zone
// ============================================================================
// The server writes every date on a public page, and the one thing it cannot learn from the
// request is where the reader is: Accept-Language says which languages they read, not their
// clock. So the browser reports its IANA zone in `ff_tz`, and every later page renders dates
// in it (engine/locale_format.py). Re-written when it changes — a laptop that travels.
(function reportTimeZone() {
  try {
    const zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
    if (!zone) return;
    const current = document.cookie.split("; ").find((c) => c.startsWith("ff_tz="));
    if (current && decodeURIComponent(current.slice(6)) === zone) return;
    document.cookie = `ff_tz=${encodeURIComponent(zone)};path=/;max-age=31536000;SameSite=Lax`;
  } catch (_err) {
    // No Intl or cookies blocked: dates stay in UTC, which is what they were.
  }
})();

// ============================================================================
// Exports
// ============================================================================

// Make everything available globally
window.fullfinity = {
  bottomChrome,
  // Core
  registry,
  t,
  patch,
  unpatch,
  patchMethod,
  unpatchMethod,
  listPatches,
  listMethodPatches,
  bus,
  api,
  toast,

  // Money
  formatMoney,

  // Images
  imageUrl,
  imageSrcset,
  IMAGE_SIZES,

  // Shared UI
  PinInput,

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
  bottomChrome,
  t,
  patch,
  unpatch,
  patchMethod,
  unpatchMethod,
  listPatches,
  listMethodPatches,
  bus,
  api,
  toast,
  formatMoney,
  imageUrl,
  imageSrcset,
  IMAGE_SIZES,
  PinInput,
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
