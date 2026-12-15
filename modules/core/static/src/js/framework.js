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
        // Mounted once the registering file has finished running, never in the middle of it. A
        // file registers its component near the top and defines its constants further down, so
        // mounting at once rendered with those constants not yet defined ("Cannot access 'GIB'
        // before initialization"), and the whole island stayed blank. A microtask runs right
        // after the current script, before the browser paints.
        queueMicrotask(() => mountComponent(name));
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
  queueMicrotask(() => mountComponent(name));   // after the registering file has run (see component())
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
// On-demand island scripts
// ============================================================================
//
// A module script that only registers islands is not a <script> on every page: the page lists
// it in #ff-island-scripts (url, the islands it registers, the hosts whose slots it fills, the
// islands it looks up by name), and it is imported the first time the page draws one of those
// islands — at load, or later when markup is added. The server decides which scripts qualify
// (engine/island_scripts.py); a script that runs code of its own stays a plain <script>.

const islandScripts = (() => {
  try {
    return JSON.parse(document.getElementById('ff-island-scripts')?.textContent || '[]');
  } catch (e) {
    return [];
  }
})();
const islandScriptLoads = {};

function loadIslandScript(entry) {
  if (!islandScriptLoads[entry.url]) {
    let settle;
    islandScriptLoads[entry.url] = new Promise((resolve) => { settle = resolve; });
    // What it looks up by name (another module's island) must be registered before it renders;
    // a script already on its way is not waited for, so two scripts naming each other load.
    const deps = islandScripts.filter((other) =>
      !islandScriptLoads[other.url]
      && (other.islands || []).some((name) => (entry.uses || []).includes(name)));
    Promise.all(deps.map(loadIslandScript))
      .then(() => import(entry.url))
      .catch((error) => console.error(`[fullfinity] Could not load ${entry.url}:`, error))
      .finally(settle);
  }
  return islandScriptLoads[entry.url];
}

function loadIslandScriptsFor(names) {
  if (!islandScripts.length || !names.size) return;
  for (const entry of islandScripts) {
    if (islandScriptLoads[entry.url]) continue;
    if ((entry.islands || []).some((n) => names.has(n)) || (entry.hosts || []).some((n) => names.has(n))) {
      loadIslandScript(entry);
    }
  }
}

function loadIslandScriptsIn(root) {
  const names = new Set();
  if (root.dataset && root.dataset.component) names.add(root.dataset.component);
  if (root.querySelectorAll) root.querySelectorAll('[data-component]').forEach((el) => names.add(el.dataset.component));
  loadIslandScriptsFor(names);
}

// ============================================================================
// Auto-mount on DOM ready
// ============================================================================

function start() {
  loadIslandScriptsIn(document);
  mountAll();
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', start);
} else {
  // DOM already loaded
  start();
}

// Watch for dynamically added components
const observer = new MutationObserver((mutations) => {
  for (const mutation of mutations) {
    for (const node of mutation.addedNodes) {
      if (node.nodeType === Node.ELEMENT_NODE) {
        // An island whose script has not loaded yet: ask for it (it mounts when it registers).
        loadIslandScriptsIn(node);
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
   * empty/204 response). Any extra fetch option (`signal`, ...) is passed straight
   * through. Never `credentials: 'omit'` on a same-origin route, public or not: the
   * `db` cookie is how a server hosting several databases knows which one the visitor
   * is on, and without it the route runs against no database at all.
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
      throw new Error(e.detail || e.details || e.error || e.message || t('Request failed'));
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
// One toast, five intents — the same card, in the same place, behaving the same way as the
// backend app's (its `notify` channel on Mantine's stacked notifications). A customer who
// moves from the backend to their account pages sees one product, not two:
//
//   - every card is the same width (the app's 440px column), so a one-word toast is not a
//     small box beside a long one;
//   - they stack at the top centre, newest in front and the rest tucked behind it, and fan
//     out when the pointer is over them;
//   - at most five are open; an error takes a slot before a success and is never pushed out
//     of sight by later ones;
//   - a progress line shows how long a toast stays, and the pointer on any toast holds them
//     all (a toast tucked behind the front one holds too — it hasn't been read yet).
//
// Colour and icon come from the intent and nothing else. The icons are the app's own
// (Lucide's outline set) and the accent hues the app's resolved palette, so the two surfaces
// are literally the same picture. The CARD reads the active website theme (--theme-surface /
// --theme-text / --theme-border), which is what makes it right on a dark theme too.
//
// Title and message are TEXT. They are set with textContent, never as markup: an error
// message from the server is data, and one containing `<` or `&` must read as written.

const TOAST_SVG = (inner, size = 18) =>
  `<svg xmlns="http://www.w3.org/2000/svg" width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" `
  + `stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${inner}</svg>`;

// Static markup only — no caller-supplied text ever reaches innerHTML.
const TOAST_ICONS = {
  success: TOAST_SVG('<circle cx="12" cy="12" r="10"/><path d="m9 12 2 2 4-4"/>'),
  error: TOAST_SVG('<circle cx="12" cy="12" r="10"/><path d="m15 9-6 6"/><path d="m9 9 6 6"/>'),
  warning: TOAST_SVG('<path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3"/><path d="M12 9v4"/><path d="M12 17h.01"/>'),
  info: TOAST_SVG('<circle cx="12" cy="12" r="10"/><path d="M12 16v-4"/><path d="M12 8h.01"/>'),
};
TOAST_ICONS.neutral = TOAST_ICONS.info;

// The app's close glyph (the one every Mantine close button draws), shared with Modal.
const CLOSE_ICON = '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 15 15" fill="none" aria-hidden="true">'
  + '<path d="M11.7816 4.03157C12.0062 3.80702 12.0062 3.44295 11.7816 3.2184C11.5571 2.99385 11.193 2.99385 10.9685 3.2184L7.50005 6.68682L4.03164 3.2184C3.80708 2.99385 3.44301 2.99385 3.21846 3.2184C2.99391 3.44295 2.99391 3.80702 3.21846 4.03157L6.68688 7.49999L3.21846 10.9684C2.99391 11.193 2.99391 11.557 3.21846 11.7816C3.44301 12.0061 3.80708 12.0061 4.03164 11.7816L7.50005 8.31316L10.9685 11.7816C11.193 12.0061 11.5571 12.0061 11.7816 11.7816C12.0062 11.557 12.0062 11.193 11.7816 10.9684L8.31322 7.49999L11.7816 4.03157Z" '
  + 'fill="currentColor" fill-rule="evenodd" clip-rule="evenodd"/></svg>';

function prefersReducedMotion() {
  // A close can run from a cleanup timer after its page (or a test's window) is torn down, when
  // matchMedia answers nothing at all: no answer means no preference, never a crash mid-close.
  const query = typeof window !== 'undefined' && window.matchMedia
    && window.matchMedia('(prefers-reduced-motion: reduce)');
  return Boolean(query && query.matches);
}

const TOAST_LIMIT = 5;            // open at once; the rest wait their turn
const TOAST_TRANSITION = 250;     // ms — enter, leave, and moving within the stack
const TOAST_STACK_GAP = 16;       // px between cards while the stack is fanned out
const TOAST_STACK_DEPTH = 4;      // cards visibly tucked behind the front one
const TOAST_EASE = 'cubic-bezier(.51,.3,0,1.21)';

const toast = {
  _container: null,
  _items: [],          // every toast raised and not yet closed (open or waiting)
  _sequence: 0,
  _hovered: false,
  _pinned: false,      // a tap on a touch screen fans the stack out until a tap elsewhere
  _expanded: false,
  _collapseTimer: null,

  /**
   * The five intents, and the entire visual vocabulary of a toast. A caller picks an
   * intent; the icon, how long it stays and how it ranks for a slot are decided here, once,
   * exactly as they are for the backend app — so the same kind of event never looks like
   * two products.
   */
  _intents: {
    success: { duration: 4000, priority: 0 },
    error: { duration: 8000, priority: 2 },
    warning: { duration: 6000, priority: 1 },
    info: { duration: 5000, priority: 0 },
    neutral: { duration: 4000, priority: 0 },
  },

  _getContainer() {
    if (this._container) return this._container;
    injectToastStyles();
    const container = document.createElement('div');
    container.id = 'fullfinity-toast-container';
    container.setAttribute('aria-live', 'polite');
    container.addEventListener('mouseenter', () => { this._hovered = true; this._layout(); });
    container.addEventListener('mouseleave', () => { this._hovered = false; this._layout(); });
    // A touch screen has no hover: a tap on the stack fans it out, a tap elsewhere folds it.
    container.addEventListener('pointerdown', (event) => {
      if (event.pointerType !== 'mouse' && !this._pinned) { this._pinned = true; this._layout(); }
    });
    document.addEventListener('pointerdown', (event) => {
      if (this._pinned && !container.contains(event.target)) { this._pinned = false; this._layout(); }
    });
    document.body.appendChild(container);
    this._container = container;
    return container;
  },

  /**
   * Show a toast notification
   * @param {Object} options - Toast options
   * @param {string} options.type - 'success' | 'error' | 'warning' | 'info' | 'neutral'
   * @param {string} [options.title] - Toast title
   * @param {string} options.message - Toast message
   * @param {number} [options.duration] - Override the intent's duration (0 to disable)
   */
  show({ type = 'info', title, message, duration } = {}) {
    if (typeof document === 'undefined') return { close() {} };
    this._getContainer();
    const kind = this._intents[type] ? type : 'info';
    const intent = this._intents[kind];

    const el = document.createElement('div');
    el.className = `ff-toast ff-toast-${kind}`;
    el.setAttribute('role', kind === 'error' || kind === 'warning' ? 'alert' : 'status');

    const icon = document.createElement('span');
    icon.className = 'ff-toast-icon';
    icon.innerHTML = TOAST_ICONS[kind];

    const body = document.createElement('div');
    body.className = 'ff-toast-body';
    if (title) {
      const heading = document.createElement('div');
      heading.className = 'ff-toast-title';
      heading.textContent = String(title);
      body.appendChild(heading);
    }
    const text = document.createElement('div');
    text.className = 'ff-toast-message';
    text.textContent = message === undefined || message === null ? '' : String(message);
    body.appendChild(text);

    const closeButton = document.createElement('button');
    closeButton.type = 'button';
    closeButton.className = 'ff-toast-close';
    closeButton.setAttribute('aria-label', t('Close'));
    closeButton.innerHTML = CLOSE_ICON;

    const progress = document.createElement('div');
    progress.className = 'ff-toast-progress';

    el.append(icon, body, closeButton, progress);

    const item = {
      el,
      progress,
      priority: intent.priority,
      sequence: this._sequence++,
      life: duration === undefined ? intent.duration : duration,
      mounted: false,
      paused: null,
      timer: null,
      closed: false,
    };
    const close = () => this._close(item);
    closeButton.addEventListener('click', close);

    this._items.push(item);
    this._layout();
    return { close };
  },

  _close(item) {
    if (item.closed) return;
    item.closed = true;
    clearTimeout(item.timer);
    this._items = this._items.filter((other) => other !== item);
    if (item.mounted) {
      const { el } = item;
      el.style.pointerEvents = 'none';
      el.style.opacity = '0';
      el.style.transform = `${el.style.transform || ''} translateY(-100%)`;
      setTimeout(() => el.remove(), prefersReducedMotion() ? 0 : TOAST_TRANSITION);
    }
    this._layout();
  },

  // Restart a toast's countdown and its progress line — from the top, as the app does: a
  // toast someone just looked at gets its full time again.
  _arm(item) {
    clearTimeout(item.timer);
    if (!(item.life > 0)) { item.progress.hidden = true; return; }
    item.progress.style.animationDuration = `${item.life}ms`;
    item.progress.style.animationName = 'none';
    void item.progress.offsetWidth;        // a fresh animation, not a resumed one
    item.progress.style.animationName = '';
    item.progress.removeAttribute('data-paused');
    item.timer = setTimeout(() => this._close(item), item.life);
  },

  _hold(item) {
    clearTimeout(item.timer);
    item.progress.setAttribute('data-paused', '');
  },

  /** Decide which toasts are open, in what order, where each sits, and which are counting. */
  _layout() {
    const container = this._container;
    if (!container) return;
    const reduced = prefersReducedMotion();

    // Which toasts get a slot: higher priority first, then first come first served. The rest
    // wait, unmounted and not counting down, until a slot frees.
    const byClaim = [...this._items].sort((a, b) => b.priority - a.priority || a.sequence - b.sequence);
    const open = new Set(byClaim.slice(0, TOAST_LIMIT));
    for (const item of this._items) {
      if (!open.has(item) && item.mounted) {
        clearTimeout(item.timer);
        item.el.remove();
        item.mounted = false;
        item.paused = null;
      }
    }

    // Front to back: higher priority in front, then newest.
    const stack = [...open].sort((a, b) => b.priority - a.priority || b.sequence - a.sequence);

    const wantExpanded = (this._hovered || this._pinned) && stack.length > 0;
    clearTimeout(this._collapseTimer);
    if (wantExpanded) {
      this._expanded = true;
    } else if (this._expanded) {
      // Fold a moment after the pointer leaves, so crossing the gap between two fanned-out
      // cards does not snap the stack shut under it.
      this._collapseTimer = setTimeout(() => { this._expanded = false; this._layout(); }, 200);
    }
    const expanded = this._expanded;

    let offset = 0;
    stack.forEach((item, index) => {
      const { el } = item;
      const entering = !item.mounted;
      if (entering) {
        el.style.transition = 'none';
        el.style.opacity = '0';
        el.style.transform = 'translateY(-100%)';
        container.appendChild(el);
        item.mounted = true;
        void el.offsetWidth;               // commit the start state so the entry animates
      }
      const depth = Math.min(index, TOAST_STACK_DEPTH);
      el.style.zIndex = String(stack.length - index);
      el.style.transition = reduced ? 'none'
        : `transform ${TOAST_TRANSITION}ms ${TOAST_EASE}, opacity ${TOAST_TRANSITION}ms ease`;
      el.style.transitionDelay = reduced || entering ? '0ms' : `${index * 30}ms`;
      el.style.opacity = !expanded && index > TOAST_STACK_DEPTH ? '0' : '1';
      if (expanded) {
        el.style.transform = `translateY(${offset}px)`;
        el.style.pointerEvents = '';
        offset += el.offsetHeight + TOAST_STACK_GAP;
      } else if (index > 0) {
        el.style.transform = `scale(${1 - depth * 0.03}) translateY(${depth * 10}px)`;
        el.style.pointerEvents = 'none';
      } else {
        el.style.transform = 'translateY(0)';
        el.style.pointerEvents = '';
      }

      // Counting down: only the front toast while folded, and none while the pointer is on
      // the stack — a toast tucked behind another has not been read yet.
      const paused = this._hovered || this._pinned || (!expanded && index > 0);
      if (paused !== item.paused) {
        item.paused = paused;
        if (paused) this._hold(item);
        else this._arm(item);
      }
    });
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

let toastStylesInjected = false;
function injectToastStyles() {
  if (toastStylesInjected) return;
  toastStylesInjected = true;
  const style = document.createElement('style');
  style.textContent = `
    /* The column: the app's 440px, top centre, and every card fills it. A width set by the
       text inside made "Restarted" a stub beside a two-line error. */
    #fullfinity-toast-container {
      --ff-toast-success: #40c057;
      --ff-toast-error: #fa5252;
      --ff-toast-warning: #fd7e14;
      --ff-toast-info: #228be6;
      --ff-toast-neutral: #868e96;

      position: fixed;
      top: 1rem;
      left: 50%;
      transform: translateX(-50%);
      width: calc(100% - 2rem);
      max-width: 440px;
      /* Above every modal (2000) and the site's sticky header: a toast reports on what the
         visitor just did, which is usually inside the modal in front of them. */
      z-index: 10000;
      display: grid;
      pointer-events: none;
    }
    /* Keyed to the PAGE's scheme (data-theme, set by the base web template), never the OS's:
       a light site must not get dark-mode toasts because the visitor's computer is dark. */
    :root[data-theme="dark"] #fullfinity-toast-container {
      --ff-toast-success: #2f9e44;
      --ff-toast-error: #e03131;
      --ff-toast-warning: #e8590c;
      --ff-toast-info: #1971c2;
      --ff-toast-neutral: #868e96;
    }
    .ff-toast {
      grid-area: 1 / 1;
      align-self: start;
      transform-origin: top center;
      box-sizing: border-box;
      position: relative;
      overflow: hidden;
      display: flex;
      align-items: center;
      width: 100%;
      padding-block: 0.625rem;
      padding-inline: 1rem 0.625rem;
      border: 1px solid var(--theme-border, #dee2e6);
      border-radius: 4px;
      background: var(--theme-surface, #fff);
      color: var(--theme-text, #1a1a1a);
      box-shadow: 0 4px 6px -1px rgba(0,0,0,0.1), 0 2px 4px -2px rgba(0,0,0,0.1);
      font-size: 0.875rem;
      line-height: 1.45;
      pointer-events: auto;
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
    .ff-toast-icon {
      flex-shrink: 0;
      display: flex;
      margin-inline-end: 0.75rem;
      color: var(--ff-toast-accent);
    }
    .ff-toast-body {
      flex: 1;
      min-width: 0;
      margin-inline-end: 0.625rem;
      overflow-wrap: anywhere;
    }
    .ff-toast-title {
      font-weight: 600;
      margin-bottom: 0.125rem;
      color: var(--theme-heading_color, var(--theme-text, #1a1a1a));
    }
    /* Supporting copy only when there's a title above it to support. */
    .ff-toast-title ~ .ff-toast-message {
      color: var(--theme-text_muted, #6b7280);
    }
    .ff-toast-close {
      flex-shrink: 0;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      width: 28px;
      height: 28px;
      padding: 0;
      border: 0;
      border-radius: 4px;
      background: transparent;
      color: var(--theme-text_muted, #6b7280);
      cursor: pointer;
    }
    .ff-toast-close:hover { background: var(--theme-hover, rgba(0,0,0,0.05)); color: var(--theme-text, #1a1a1a); }
    .ff-toast-close:focus-visible { outline: 2px solid var(--theme-primary, #1a1a1a); outline-offset: 1px; }
    /* How long it stays: a line along the bottom that fills, in the intent's colour. */
    .ff-toast-progress {
      position: absolute;
      bottom: 0;
      inset-inline-start: 0;
      width: 100%;
      height: 3px;
      background: var(--ff-toast-accent);
      transform: scaleX(0);
      transform-origin: left center;
      animation-name: ff-toast-progress;
      animation-timing-function: linear;
      animation-fill-mode: forwards;
      transition: opacity 200ms ease;
    }
    [dir="rtl"] .ff-toast-progress { transform-origin: right center; }
    .ff-toast-progress[data-paused] { opacity: 0; animation-play-state: paused; }
    @keyframes ff-toast-progress { from { transform: scaleX(0); } to { transform: scaleX(1); } }
    @media (prefers-reduced-motion: reduce) {
      .ff-toast-progress { animation: none; display: none; }
    }
    .ff-toast-success { --ff-toast-accent: var(--ff-toast-success); }
    .ff-toast-error   { --ff-toast-accent: var(--ff-toast-error); }
    .ff-toast-warning { --ff-toast-accent: var(--ff-toast-warning); }
    .ff-toast-info    { --ff-toast-accent: var(--ff-toast-info); }
    .ff-toast-neutral { --ff-toast-accent: var(--ff-toast-neutral); }
  `;
  document.head.appendChild(style);
}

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
// Shared UI styles — tabs and the modal
// ============================================================================
// Injected once, the first time either is used, and drawn from the page's theme variables
// (--theme-surface / --theme-text / --theme-border / --theme-primary) so both read correctly on
// a dark theme and on every website theme without a stylesheet of their own.
let uiStylesInjected = false;
function injectUiStyles() {
  if (uiStylesInjected || typeof document === 'undefined') return;
  uiStylesInjected = true;
  const style = document.createElement('style');
  style.textContent = `
    .ff-tabs { display: flex; gap: 0.25rem; border-bottom: 1px solid var(--theme-border, #dee2e6);
      overflow-x: auto; scrollbar-width: none; -webkit-overflow-scrolling: touch; }
    .ff-tabs::-webkit-scrollbar { display: none; }
    .ff-tab { display: inline-flex; align-items: center; gap: 0.4rem; padding: 0.625rem 0.875rem;
      background: none; border: 0; border-bottom: 2px solid transparent; margin-bottom: -1px;
      color: var(--theme-text_muted, #6c757d); font: inherit; font-size: 0.875rem; font-weight: 500;
      white-space: nowrap; cursor: pointer; }
    .ff-tab:hover { color: var(--theme-text, #212529); }
    .ff-tab[aria-selected="true"] { color: var(--theme-heading_color, var(--theme-text, #212529));
      border-bottom-color: var(--theme-primary, #1a1a1a); font-weight: 600; }
    .ff-tab:focus-visible { outline: 2px solid var(--theme-primary, #1a1a1a); outline-offset: -2px; }
    .ff-tab-badge { font-size: 0.6875rem; font-weight: 600; padding: 0 0.4rem; border-radius: 999px;
      background: var(--theme-hover, rgba(0,0,0,.06)); color: var(--theme-text, #212529); }
    /* Modal — the app's dialog: centred, 440px by default, a title bar with its close button,
       and a fade-down on the way in (the same 200ms the app uses). */
    .ff-modal-root { position: fixed; inset: 0; z-index: 2000; display: flex; align-items: center;
      justify-content: center; box-sizing: border-box; padding: 5dvh 5vw; }
    .ff-modal-root[hidden] { display: none; }
    .ff-modal-root[data-state="closing"] { pointer-events: none; }
    .ff-modal-overlay { position: absolute; inset: 0; background: rgba(0, 0, 0, 0.6); }
    .ff-modal { position: relative; box-sizing: border-box; display: flex; flex-direction: column;
      flex: 0 1 var(--ff-modal-size, 440px); max-width: 100%; max-height: 100%; overflow-y: auto;
      background: var(--theme-surface, #fff); color: var(--theme-text, #212529); text-align: start;
      border-radius: var(--theme-radius, .5rem); outline: none;
      box-shadow: 0 20px 25px -5px rgba(0,0,0,.1), 0 8px 10px -6px rgba(0,0,0,.1); }
    /* A shadow does not show on a near-black page; a hairline does. */
    :root[data-theme="dark"] .ff-modal { border: 1px solid var(--theme-border, #2d2d2d); }
    /* Lightbox — a picture, full screen. Dark in either scheme on purpose: a photo or a
       screenshot is judged against black, the way every image viewer shows one, so these
       colours are fixed rather than the theme's. The frame takes no clicks, so everything
       around the picture is the backdrop and closes it. */
    .ff-lightbox { padding: 4dvh 4vw; }
    .ff-lightbox .ff-lightbox-overlay { background: rgba(0, 0, 0, 0.92); cursor: zoom-out; }
    .ff-lightbox .ff-lightbox-frame { flex: 1 1 auto; width: 100%; height: 100%; max-height: none;
      overflow: visible; align-items: center; justify-content: center; background: none;
      border: 0; border-radius: 0; box-shadow: none; pointer-events: none; }
    .ff-lightbox-image { display: block; max-width: 100%; max-height: 100%; object-fit: contain;
      pointer-events: auto; cursor: default; }
    .ff-lightbox .ff-lightbox-close { position: fixed; top: 1rem; inset-inline-end: 1rem;
      width: 2.5rem; height: 2.5rem; border-radius: 50%; pointer-events: auto; color: #fff;
      background: rgba(255, 255, 255, 0.15); border: 1px solid rgba(255, 255, 255, 0.3); }
    .ff-lightbox .ff-lightbox-close:hover { background: rgba(255, 255, 255, 0.25); color: #fff; }
    /* A picture fades in and out where it is; the dialog's slide would carry the ✕ with it. */
    .ff-modal-root.ff-lightbox[data-state="open"] .ff-lightbox-frame { animation: ff-modal-fade 200ms ease; }
    .ff-modal-root.ff-lightbox[data-state="closing"] .ff-lightbox-frame { animation: ff-modal-fade 150ms ease reverse forwards; }
    [data-lightbox] img:not(a img):not(button img), img[data-lightbox] { cursor: zoom-in; }
    .ff-modal > form { display: flex; flex-direction: column; min-height: 0; margin: 0; }
    .ff-modal-header { position: sticky; top: 0; z-index: 1; display: flex; align-items: center;
      justify-content: space-between; gap: 1rem; box-sizing: border-box; min-height: 60px;
      padding: 1.25rem; padding-inline-end: 0.9375rem; background: inherit; }
    .ff-modal-title { margin: 0; font-size: 1.125rem; font-weight: 600; line-height: 1.3;
      color: var(--theme-heading_color, var(--theme-text, #212529)); }
    .ff-modal-close { flex-shrink: 0; display: inline-flex; align-items: center; justify-content: center;
      width: 28px; height: 28px; padding: 0; border: 0; border-radius: 4px; background: transparent;
      color: var(--theme-text_muted, #6c757d); cursor: pointer; }
    .ff-modal-close:hover { background: var(--theme-hover, rgba(0,0,0,.05)); color: var(--theme-text, #212529); }
    .ff-modal-close:focus-visible, .ff-modal-btn:focus-visible {
      outline: 2px solid var(--theme-primary, #1a1a1a); outline-offset: 2px; }
    .ff-modal-body { padding: 0 1.25rem 1.25rem; }
    .ff-modal > .ff-modal-body:first-child,
    .ff-modal > form:first-child > .ff-modal-body:first-child { padding-top: 1.25rem; }
    .ff-modal-footer { display: flex; justify-content: flex-end; flex-wrap: wrap; gap: 0.5rem;
      padding: 0 1.25rem 1.25rem; }
    .ff-modal-message { margin: 0; font-size: 0.875rem; line-height: 1.55; }
    .ff-modal-btn { display: inline-flex; align-items: center; justify-content: center; gap: 0.375rem;
      height: 36px; padding: 0 1.125rem; border-radius: var(--theme-radius-sm, .25rem); font: inherit;
      font-size: 0.875rem; font-weight: 600; cursor: pointer; border: 1px solid var(--theme-border, #dee2e6);
      background: var(--theme-surface, #fff); color: var(--theme-text, #212529); }
    .ff-modal-btn:hover { background: var(--theme-hover, rgba(0,0,0,.05)); }
    .ff-modal-btn-primary { background: var(--theme-primary, #1a1a1a); border-color: var(--theme-primary, #1a1a1a);
      color: var(--theme-primary-foreground, #fff); }
    .ff-modal-btn-primary:hover { background: var(--theme-primary-hover, var(--theme-primary, #1a1a1a)); }
    /* A destructive confirmation is red whatever the theme's primary is: it is a warning,
       not a brand moment. */
    .ff-modal-btn-danger, .ff-modal-btn-danger:hover { background: var(--theme-danger, #dc2626);
      border-color: var(--theme-danger, #dc2626); color: var(--theme-danger-foreground, #fff); }
    .ff-modal-btn-danger:hover { filter: brightness(0.95); }
    .ff-modal-btn:disabled, .ff-modal-btn:disabled:hover { opacity: 0.5; cursor: default; filter: none; }
    .ff-modal-type { display: grid; gap: 0.375rem; margin-top: 1rem; font-size: 0.875rem; }
    .ff-modal-type input { height: 36px; padding: 0 0.75rem; font: inherit; color: inherit;
      background: var(--theme-surface, #fff); border: 1px solid var(--theme-border, #dee2e6);
      border-radius: var(--theme-radius-sm, .25rem); }
    .ff-modal-root[data-state="open"] .ff-modal-overlay { animation: ff-modal-fade 200ms ease; }
    .ff-modal-root[data-state="open"] .ff-modal { animation: ff-modal-in 200ms ease; }
    .ff-modal-root[data-state="closing"] .ff-modal-overlay { animation: ff-modal-fade 150ms ease reverse forwards; }
    .ff-modal-root[data-state="closing"] .ff-modal { animation: ff-modal-out 150ms ease forwards; }
    @keyframes ff-modal-fade { from { opacity: 0; } }
    @keyframes ff-modal-in { from { opacity: 0; transform: translateY(-30px); } }
    @keyframes ff-modal-out { to { opacity: 0; transform: translateY(-30px); } }
    @media (prefers-reduced-motion: reduce) {
      .ff-modal-root .ff-modal, .ff-modal-root .ff-modal-overlay { animation: none !important; }
    }
  `;
  document.head.appendChild(style);
}

// ============================================================================
// Skeletons — the shape of content that is still loading
// ============================================================================
// Draw what is coming, not a "Loading…" line: the block keeps its size, so nothing moves when
// the content lands. Styled by the framework's stylesheet (core/static/src/css/framework.css),
// which every page that loads the framework links; the colours follow the surrounding text, so
// a skeleton reads on any theme.
//
//   if (!orders) return html`<div aria-busy="true">
//     <${Skeleton} height="2rem" width="40%" />
//     <${SkeletonText} lines=${3} />
//   </div>`;
//   html`Total: ${total == null ? html`<${Skeleton} inline width="5em" />` : formatMoney(total, cur, loc)}`;
//
// The shapes are hidden from screen readers; mark the region they stand in `aria-busy="true"`.
// A template can render the same classes inside a mount (`<div class="ff-skeleton"></div>`) —
// they show until the island mounts, and the framework clears them when it does.
function Skeleton({ width, height, circle = false, inline = false, radius, class: extra = '', style = '' } = {}) {
  const cls = ['ff-skeleton', circle && 'ff-skeleton-circle', inline && 'ff-skeleton-inline', extra]
    .filter(Boolean).join(' ');
  const css = [
    width != null && `width:${width}`,
    height != null && `height:${height}`,
    radius != null && `border-radius:${radius}`,
    style,
  ].filter(Boolean).join(';');
  return inline
    ? html`<span class=${cls} style=${css || undefined} aria-hidden="true"></span>`
    : html`<div class=${cls} style=${css || undefined} aria-hidden="true"></div>`;
}

// Lines of text: full width, the last one shorter, as a paragraph ends.
function SkeletonText({ lines = 3, lastWidth = '60%', class: extra = '' } = {}) {
  const count = Math.max(1, lines);
  return html`<div class=${`ff-skeleton-lines ${extra}`.trim()} aria-hidden="true">
    ${Array.from({ length: count }, (_, i) => html`
      <div key=${i} class="ff-skeleton ff-skeleton-text"
           style=${count > 1 && i === count - 1 ? `width:${lastWidth}` : undefined}></div>`)}
  </div>`;
}

// A picture's box (`ff-skeleton-media`) shimmers until its image has loaded or failed; then it
// is marked `is-loaded` and the box shows the picture on its own ground. `load` and `error` do
// not bubble, so they are caught on the way down; an image already complete when the page
// starts (from the cache) is settled by the first scan. An image an island draws later is a new
// element, which fires its own `load`, cached or not.
function settleMediaSkeleton(img) {
  if (!(img instanceof HTMLImageElement)) return;
  const box = img.closest('.ff-skeleton-media');
  if (box) box.classList.add('is-loaded');
}
if (typeof document !== 'undefined') {
  document.addEventListener('load', (e) => settleMediaSkeleton(e.target), true);
  document.addEventListener('error', (e) => settleMediaSkeleton(e.target), true);
  const settleComplete = () => document
    .querySelectorAll('.ff-skeleton-media:not(.is-loaded) img')
    .forEach((img) => { if (img.complete) settleMediaSkeleton(img); });
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', settleComplete);
  else settleComplete();
}

// ============================================================================
// Tabs — a row of sections, one shown at a time
// ============================================================================
// The island owns what each tab shows; this draws the strip and keeps it accessible
// (role=tablist, arrow keys, Home/End). On a phone the strip scrolls sideways rather than
// wrapping, so a section never jumps to a second line under the thumb.
//
//   const [tab, setTab] = useState('overview');
//   html`<${Tabs} value=${tab} onChange=${setTab} label=${t('Server sections')}
//                 tabs=${[{ key: 'overview', label: t('Overview'), icon: 'bi-speedometer2' }, …]} />`
//
// `syncHash` keeps the chosen tab in the address (#backups), so a link — from an email, or a
// reload — opens that section. Hold the tab with `useHashTab` (below), not a bare useState: the
// strip only hears the address after the first paint, so a page that starts on its default tab
// paints that tab and then jumps to the one in the address.
// The tab a page opens on: the one in the address (`#backups`) when it names one of `keys`, else
// `defaultKey` — decided before the first paint, so a reload on a tab draws that tab at once.
// Pair it with `<Tabs syncHash>`, which keeps the address in step as the tab changes.
//   const [tab, setTab] = useHashTab('overview', ['overview', 'backups', 'settings']);
function useHashTab(defaultKey, keys = null) {
  return useState(() => {
    const key = decodeURIComponent((window.location.hash || '').slice(1));
    return key && (!keys || keys.includes(key)) ? key : defaultKey;
  });
}

function Tabs({ tabs = [], value, onChange, label, syncHash = false }) {
  injectUiStyles();
  const refs = useRef({});
  useEffect(() => {
    if (!syncHash) return undefined;
    const fromHash = () => {
      const key = decodeURIComponent((window.location.hash || '').slice(1));
      if (key && key !== value && tabs.some((tab) => tab.key === key) && onChange) onChange(key);
    };
    fromHash();
    window.addEventListener('hashchange', fromHash);
    return () => window.removeEventListener('hashchange', fromHash);
  }, [syncHash, tabs.map((tab) => tab.key).join('|')]);

  function choose(key) {
    if (onChange) onChange(key);
    if (syncHash && window.history && window.history.replaceState) {
      window.history.replaceState(null, '', `#${encodeURIComponent(key)}`);
    }
    const el = refs.current[key];
    if (el) {
      el.focus();
      if (el.scrollIntoView) el.scrollIntoView({ block: 'nearest', inline: 'nearest' });
    }
  }

  function onKeyDown(e, index) {
    let next = null;
    if (e.key === 'ArrowRight') next = (index + 1) % tabs.length;
    else if (e.key === 'ArrowLeft') next = (index - 1 + tabs.length) % tabs.length;
    else if (e.key === 'Home') next = 0;
    else if (e.key === 'End') next = tabs.length - 1;
    if (next === null) return;
    e.preventDefault();
    choose(tabs[next].key);
  }

  return html`
    <div class="ff-tabs" role="tablist" aria-label=${label || undefined}>
      ${tabs.map((tab, index) => html`
        <button key=${tab.key} type="button" role="tab" class="ff-tab"
                id=${`ff-tab-${tab.key}`}
                ref=${(el) => { refs.current[tab.key] = el; }}
                aria-selected=${tab.key === value ? 'true' : 'false'}
                tabindex=${tab.key === value ? 0 : -1}
                onClick=${() => choose(tab.key)}
                onKeyDown=${(e) => onKeyDown(e, index)}>
          ${tab.icon && html`<i class=${`bi ${tab.icon}`} aria-hidden="true"></i>`}
          <span>${tab.label}</span>
          ${tab.badge !== undefined && tab.badge !== null && tab.badge !== '' && html`<span class="ff-tab-badge">${tab.badge}</span>`}
        </button>
      `)}
    </div>
  `;
}

// ============================================================================
// Modal — one dialog for every server-rendered page
// ============================================================================
// The website, shop and portal had one shared dialog (confirm) and every module that needed
// anything more built its own: the forum's report form, the portal's signature pad, the
// payment picker. Each had its own backdrop, header, close button and keyboard behaviour,
// and none looked like the backend app. This is the one — the app's modal (centred, a title
// bar with its close button, body, footer, the same sizes), drawn from the page's theme.
//
// It is a fixed overlay with its own focus trap, deliberately NOT the browser's <dialog>
// top layer: a payment gateway that draws its own checkout over the page (Razorpay) must sit
// above the picker that opened it, and a toast raised by the action inside a modal must be
// readable and clickable. Neither can rise above the top layer.
//
// Three ways in, one behaviour:
//
//   // 1. An island renders it — `opened` drives it, `onClose` answers ✕ / Escape / backdrop.
//   html`<${Modal} opened=${open} onClose=${() => setOpen(false)} title=${t('Report post')}
//                  footer=${html`<button …>${t('Send')}</button>`}>…body…<//>`
//
//   // 2. The page renders the markup (so other modules can patch it by data-anchor):
//   //    <div class="ff-modal-root" id="sign-modal" hidden> … see the docs … </div>
//   modal.open(document.getElementById('sign-modal'));
//   modal.close(document.getElementById('sign-modal'));
//
//   // 3. A question with a yes/no answer — confirm(), below, is built on it.

const MODAL_SIZES = { xs: 320, sm: 380, md: 440, lg: 620, xl: 780 };
const MODAL_EXIT_MS = 150;

const modalStack = [];                 // open modals, topmost last
const modalState = new WeakMap();      // root element -> { open, onDismiss, returnFocus, timer }
let modalScrollLock = null;

function modalSize(size) {
  if (typeof size === 'number') return `${size}px`;
  return MODAL_SIZES[size] ? `${MODAL_SIZES[size]}px` : (size || `${MODAL_SIZES.md}px`);
}

// Lock the element whose overflow the VIEWPORT uses, never another. When <html> is
// overflow:visible the viewport takes <body>'s overflow, so that is the one to lock. Locking
// <html> instead stops that hand-over: a body a theme gave overflow-x:hidden then becomes a
// scroll box of its own, scrolled to its top, and every sticky header and sidebar jumped out
// of view the moment a dialog opened (the fullfinity.com theme does exactly that).
function lockPageScroll() {
  if (modalScrollLock !== null) return;
  const root = document.documentElement;
  const style = getComputedStyle(root);
  const target = style.overflowX === 'visible' && style.overflowY === 'visible' ? document.body : root;
  modalScrollLock = { target, overflow: target.style.overflow };
  target.style.overflow = 'hidden';    // the base template keeps a stable gutter: no reflow
}

function unlockPageScroll() {
  if (modalScrollLock === null || modalStack.length) return;
  modalScrollLock.target.style.overflow = modalScrollLock.overflow;
  modalScrollLock = null;
}

function modalDismiss(root) {
  const state = modalState.get(root);
  if (!state || !state.open) return;
  if (state.onDismiss) state.onDismiss();
  else modalClose(root);
}

const MODAL_TABBABLE = 'a[href], area[href], button:not([disabled]), input:not([disabled]):not([type="hidden"]), '
  + 'select:not([disabled]), textarea:not([disabled]), iframe, [contenteditable="true"], [tabindex]:not([tabindex="-1"])';

let modalKeysInstalled = false;
function installModalKeys() {
  if (modalKeysInstalled) return;
  modalKeysInstalled = true;
  document.addEventListener('keydown', (event) => {
    const root = modalStack[modalStack.length - 1];
    if (!root) return;
    if (event.key === 'Escape' && !event.defaultPrevented) {
      event.preventDefault();
      modalDismiss(root);
      return;
    }
    if (event.key !== 'Tab') return;
    // Keep Tab inside the dialog. Only Tab: a click into something outside it (a gateway's
    // own checkout frame) is the visitor's to make.
    const panel = root.querySelector('.ff-modal') || root;
    const stops = [...panel.querySelectorAll(MODAL_TABBABLE)].filter((el) => el.offsetParent !== null || el === document.activeElement);
    if (!stops.length) { event.preventDefault(); panel.focus(); return; }
    const first = stops[0];
    const last = stops[stops.length - 1];
    if (event.shiftKey && (document.activeElement === first || !panel.contains(document.activeElement))) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && (document.activeElement === last || !panel.contains(document.activeElement))) {
      event.preventDefault();
      first.focus();
    }
  });
}

/**
 * Open a modal whose markup is already on the page (`.ff-modal-root`).
 * @param {HTMLElement} root
 * @param {Object} [options]
 * @param {Function} [options.onDismiss] - Answers ✕, Escape and the backdrop instead of closing.
 */
function modalOpen(root, { onDismiss } = {}) {
  if (!root) return;
  injectUiStyles();
  installModalKeys();
  let state = modalState.get(root);
  if (state && state.open) { state.onDismiss = onDismiss; return; }
  if (state) clearTimeout(state.timer);
  state = { open: true, onDismiss, returnFocus: document.activeElement, timer: null };
  modalState.set(root, state);

  if (!root.dataset.ffModalBound) {
    root.dataset.ffModalBound = '1';
    root.addEventListener('click', (event) => {
      const dismiss = event.target.closest && event.target.closest('[data-ff-modal-dismiss]');
      if (dismiss && root.contains(dismiss)) modalDismiss(root);
    });
  }

  // Server-rendered markup leaves its close button empty; the glyph lives here, once.
  root.querySelectorAll('.ff-modal-close:empty').forEach((button) => { button.innerHTML = CLOSE_ICON; });
  root.hidden = false;
  root.setAttribute('data-state', 'open');
  modalStack.push(root);
  lockPageScroll();
  // A field may ask for the cursor (`data-autofocus`); otherwise the dialog itself takes
  // focus — never its close button, which would open every dialog with a ring around ✕.
  const target = root.querySelector('[data-autofocus]') || root.querySelector('.ff-modal');
  if (target) target.focus({ preventScroll: true });
}

/** Close a modal opened with `modal.open` (or by a `Modal`). Fires `ff-modal-closed` once gone. */
function modalClose(root) {
  const state = root && modalState.get(root);
  if (!state || !state.open) return;
  state.open = false;
  const index = modalStack.indexOf(root);
  if (index >= 0) modalStack.splice(index, 1);
  root.setAttribute('data-state', 'closing');
  const done = () => {
    root.hidden = true;
    root.removeAttribute('data-state');
    unlockPageScroll();
    const back = state.returnFocus;
    if (back && back.isConnected && typeof back.focus === 'function'
        && (root.contains(document.activeElement) || document.activeElement === document.body)) {
      back.focus({ preventScroll: true });
    }
    root.dispatchEvent(new CustomEvent('ff-modal-closed'));
  };
  if (prefersReducedMotion()) done();
  else state.timer = setTimeout(done, MODAL_EXIT_MS);
}

// A Modal unmounted while open (its island re-rendered it away): release the page at once.
function modalForget(root) {
  const state = root && modalState.get(root);
  if (!state) return;
  clearTimeout(state.timer);
  const index = modalStack.indexOf(root);
  if (index >= 0) modalStack.splice(index, 1);
  state.open = false;
  unlockPageScroll();
}

const modal = { open: modalOpen, close: modalClose };

let modalIds = 0;

/**
 * The dialog, for islands. Rendered into its own element on <body>, so a parent's overflow,
 * transform or stacking can never clip it or sink it under the site header.
 *
 * @param {boolean} opened
 * @param {Function} onClose - ✕, Escape, the backdrop.
 * @param {*} [title]
 * @param {string|number} [size] - xs | sm | md (default) | lg | xl, or a width.
 * @param {*} [footer] - Buttons, end-aligned beneath the body.
 * @param {Object} [form] - Attributes for a <form> wrapping body + footer, so a submit button
 *                          in the footer posts the fields in the body.
 * @param {boolean} [withCloseButton=true]
 * @param {Function} [onClosed] - After the closing animation, once it is off the screen.
 */
function Modal({
  opened = false, onClose, title, size = 'md', footer, form, withCloseButton = true,
  onClosed, children,
}) {
  const host = useRef(null);
  const ids = useRef(null);
  const latest = useRef({});
  latest.current = { onClose, onClosed };
  if (!ids.current) ids.current = `ff-modal-${++modalIds}`;

  useEffect(() => {
    const element = document.createElement('div');
    document.body.appendChild(element);
    host.current = element;
    const onDone = () => latest.current.onClosed && latest.current.onClosed();
    // Capture: the event is fired on the root inside this host and does not bubble.
    element.addEventListener('ff-modal-closed', onDone, true);
    return () => {
      modalForget(element.firstElementChild);
      render(null, element);
      element.remove();
    };
  }, []);

  useEffect(() => {
    const element = host.current;
    if (!element) return;
    injectUiStyles();
    const titleId = `${ids.current}-title`;
    const header = (title || withCloseButton) && html`
      <div class="ff-modal-header">
        ${title ? html`<h2 class="ff-modal-title" id=${titleId}>${title}</h2>` : html`<span></span>`}
        ${withCloseButton && html`
          <button type="button" class="ff-modal-close" aria-label=${t('Close')} data-ff-modal-dismiss
                  dangerouslySetInnerHTML=${{ __html: CLOSE_ICON }}></button>`}
      </div>`;
    const body = html`<div class="ff-modal-body">${children}</div>`;
    const foot = footer && html`<div class="ff-modal-footer">${footer}</div>`;
    render(html`
      <div class="ff-modal-root">
        <div class="ff-modal-overlay" data-ff-modal-dismiss></div>
        <div class="ff-modal" role="dialog" aria-modal="true" tabindex="-1"
             aria-labelledby=${title ? titleId : undefined}
             style=${`--ff-modal-size: ${modalSize(size)}`}>
          ${header}
          ${form ? html`<form ...${form}>${body}${foot}</form>` : html`${body}${foot}`}
        </div>
      </div>`, element);
    const root = element.firstElementChild;
    const state = modalState.get(root);
    if (opened) {
      modalOpen(root, { onDismiss: () => latest.current.onClose && latest.current.onClose() });
    } else if (state && state.open) {
      modalClose(root);
    } else if (!state) {
      root.hidden = true;                 // mounted closed: nothing on screen yet
    }
  });

  return null;
}

// ============================================================================
// lightbox — one picture, full screen
// ============================================================================
// The product page's main picture and every screenshot in a help article open this way:
//
//   lightbox.open({ src: '/…/full.webp', alt: 'Nimbus Ergo Chair' });
//
//   <div data-lightbox> … any <img> inside opens full screen on click or Enter … </div>
//   <img data-lightbox data-lightbox-src="/…/original.png" …>   (a larger file than the shown one)
//
// It is a dialog on the modal stack above, so Escape, the backdrop, ✕, the focus it gives back
// and the page-scroll lock are the modal's own and behave exactly as every other dialog does.
// The image is fetched only when opened. A picture inside a link or a button is left alone:
// the click belongs to the link.
let lightboxRoot = null;

function lightboxElement() {
  if (lightboxRoot && lightboxRoot.isConnected) return lightboxRoot;
  injectUiStyles();
  const root = document.createElement('div');
  root.className = 'ff-modal-root ff-lightbox';
  root.hidden = true;
  root.innerHTML = '<div class="ff-modal-overlay ff-lightbox-overlay" data-ff-modal-dismiss></div>'
    + '<div class="ff-modal ff-lightbox-frame" role="dialog" aria-modal="true" tabindex="-1">'
    + '<img class="ff-lightbox-image" alt="">'
    + '<button type="button" class="ff-modal-close ff-lightbox-close" data-ff-modal-dismiss></button>'
    + '</div>';
  // Text, not markup: a translation can never inject anything.
  root.querySelector('.ff-lightbox-close').setAttribute('aria-label', t('Close'));
  document.body.appendChild(root);
  lightboxRoot = root;
  return root;
}

/**
 * Show one picture full screen.
 * @param {Object} picture
 * @param {string} picture.src - The address to show: the largest one worth fetching.
 * @param {string} [picture.alt] - Read out as the dialog's name.
 */
function lightboxOpen({ src, alt = '' } = {}) {
  if (!src || typeof document === 'undefined') return;
  const root = lightboxElement();
  const img = root.querySelector('.ff-lightbox-image');
  img.src = src;
  img.alt = alt;
  root.querySelector('.ff-lightbox-frame').setAttribute('aria-label', alt || t('Image'));
  modalOpen(root);
}

function lightboxClose() {
  if (lightboxRoot) modalClose(lightboxRoot);
}

const lightbox = { open: lightboxOpen, close: lightboxClose };

// The picture a click or key on `target` would open, or null.
function lightboxPicture(target) {
  const img = target && target.closest ? target.closest('img') : null;
  if (!img || !img.closest('[data-lightbox]')) return null;
  if (img.closest('a[href], button, .ff-lightbox')) return null;
  return img;
}

function openLightboxPicture(img) {
  lightboxOpen({ src: img.dataset.lightboxSrc || img.currentSrc || img.src, alt: img.alt || '' });
}

// A picture has to be reachable by keyboard to be opened by one; these are the pictures on the
// page when it loads (a server-rendered article). An island that draws pictures later opens
// them with `lightbox.open` from its own handler.
function markLightboxPictures(scope) {
  const pictures = scope.querySelectorAll('[data-lightbox] img, img[data-lightbox]');
  if (pictures.length) injectUiStyles();   // the zoom-in cursor, before anything is opened
  pictures.forEach((img) => {
    if (!lightboxPicture(img) || img.hasAttribute('tabindex')) return;
    img.setAttribute('tabindex', '0');
    img.setAttribute('role', 'button');
    img.setAttribute('aria-label', img.alt ? t('Enlarge image: {name}', { name: img.alt }) : t('Enlarge image'));
  });
}

if (typeof document !== 'undefined') {
  document.addEventListener('click', (event) => {
    if (event.defaultPrevented || event.button !== 0) return;
    const img = lightboxPicture(event.target);
    if (!img) return;
    event.preventDefault();
    openLightboxPicture(img);
  });
  document.addEventListener('keydown', (event) => {
    if (event.key !== 'Enter' && event.key !== ' ') return;
    const img = event.target instanceof HTMLImageElement ? lightboxPicture(event.target) : null;
    if (!img) return;
    event.preventDefault();
    openLightboxPicture(img);
  });
  const markAll = () => markLightboxPictures(document);
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', markAll);
  else markAll();
}

// ============================================================================
// confirm — ask before doing something that cannot be taken back
// ============================================================================
// The browser's own `window.confirm` cannot say what is at stake in the page's words or
// colours, and titles itself with the site's address. This is the one:
//
//   if (await confirm({ title: t('Delete server'), message: t('…'),
//                       confirmLabel: t('Delete'), danger: true })) { … }
//
// Resolves true when confirmed, false when cancelled (Cancel, ✕, Escape, or the backdrop).
//
// `typeToConfirm: '<text>'` makes the person type that text (a server's or a record's name)
// before the confirming button enables — for what destroys data that cannot be got back. The
// field has the cursor, and Enter confirms only once what is typed matches (spaces around it and
// letter case aside). A route that does such a thing should also ask for the typed text in its
// request, so the dialog is not the only guard.
// A server-rendered form asks the same question with `data-confirm` (see below).
const typedMatches = (typed, expected) =>
  String(typed || '').trim().toLowerCase() === String(expected || '').trim().toLowerCase();

function confirmDialog({ title = '', message = '', confirmLabel, cancelLabel, danger = false, typeToConfirm = null } = {}) {
  const asks = typeToConfirm !== null && typeToConfirm !== undefined && String(typeToConfirm) !== '';
  return new Promise((resolve) => {
    const holder = document.createElement('div');
    document.body.appendChild(holder);
    let answered = false;

    function Confirm() {
      const [open, setOpen] = useState(true);
      const [typed, setTyped] = useState('');
      const ready = !asks || typedMatches(typed, typeToConfirm);
      const answer = (value) => {
        if (answered || (value && !ready)) return;
        answered = true;
        resolve(value);
        setOpen(false);
      };
      const onKeyDown = (e) => {
        if (e.key !== 'Enter') return;
        e.preventDefault();
        if (ready) answer(true);
      };
      // Focus stays on the dialog itself (Modal puts it there), never a button: a focused
      // button opens the question with a ring around one answer, as if pre-chosen — the app's
      // dialogs follow the same rule. Escape answers no; Tab reaches both buttons.
      return html`
        <${Modal} opened=${open} size="sm" title=${title} onClose=${() => answer(false)}
                  onClosed=${() => { render(null, holder); holder.remove(); }}
                  footer=${html`
                    <button type="button" class="ff-modal-btn" onClick=${() => answer(false)}>
                      ${cancelLabel || t('Cancel')}
                    </button>
                    <button type="button"
                            class=${`ff-modal-btn ${danger ? 'ff-modal-btn-danger' : 'ff-modal-btn-primary'}`}
                            disabled=${!ready} onClick=${() => answer(true)}>
                      ${confirmLabel || t('Confirm')}
                    </button>`}>
          ${message && html`<p class="ff-modal-message">${message}</p>`}
          ${asks && html`
            <label class="ff-modal-type">
              <span>${t('Type {text} to confirm.', { text: typeToConfirm })}</span>
              <input type="text" data-autofocus value=${typed} autocomplete="off" autocapitalize="off"
                     spellcheck="false" onInput=${(e) => setTyped(e.target.value)} onKeyDown=${onKeyDown} />
            </label>`}
        <//>`;
    }

    render(html`<${Confirm} />`, holder);
  });
}

// A server-rendered form asks before it posts: `data-confirm` is the question, and
// `data-confirm-title`, `data-confirm-label` and `data-confirm-danger` dress it. Without
// JavaScript the form simply posts — the server's own checks still apply.
//
//   <form method="post" action="/forum/post/7/delete" data-confirm="Delete this post?"
//         data-confirm-label="Delete" data-confirm-danger>
(function installFormConfirm() {
  if (typeof document === 'undefined') return;
  document.addEventListener('submit', async (event) => {
    const form = event.target;
    if (!(form instanceof HTMLFormElement) || !form.hasAttribute('data-confirm')) return;
    if (form.dataset.ffConfirmed === '1') { delete form.dataset.ffConfirmed; return; }
    event.preventDefault();
    const submitter = event.submitter || null;
    const ok = await confirmDialog({
      title: form.getAttribute('data-confirm-title') || '',
      message: form.getAttribute('data-confirm'),
      confirmLabel: form.getAttribute('data-confirm-label') || undefined,
      danger: form.hasAttribute('data-confirm-danger'),
    });
    if (!ok) return;
    form.dataset.ffConfirmed = '1';
    if (form.requestSubmit) form.requestSubmit(submitter && submitter.form === form ? submitter : undefined);
    else form.submit();
  }, true);
})();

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

// The plural twin of `t`, matching the server's `t_plural` and the app's `tPlural`.
//
// `t()` stores one string per message, so a sentence whose wording changes with a count has
// nowhere to put its other forms — and a language with more than two cannot be written at all.
// Write both English forms; the plural is the catalogue key, the singular the untranslated
// fallback:
//
//   tPlural('{count} backup', '{count} backups', n)
//
// The reader's language decides the CLDR category through `Intl.PluralRules` — the same data
// the server reads through Babel — taken from the page's <html lang>. A missing form falls back
// to that language's "other", then to the English pair. The key format and the expected
// categories are pinned to the server by core/tests/plural_cases.json.
const PLURAL_KEY_SEPARATOR = "\u001e";

function pageLocaleTag() {
  return (typeof document !== "undefined" && document.documentElement && document.documentElement.lang) || "en";
}

function tPlural(one, other, count, params) {
  const dict = (typeof window !== "undefined" && window.__ffTranslations) || {};
  let text = null;
  try {
    const category = new Intl.PluralRules(pageLocaleTag()).select(Number(count));
    text = dict[`${other}${PLURAL_KEY_SEPARATOR}${category}`];
    if (text == null) text = dict[`${other}${PLURAL_KEY_SEPARATOR}other`];
    if (text == null) text = dict[other];
  } catch (_err) {
    text = null;
  }
  if (text == null) text = Number(count) === 1 ? one : other;
  const replacements = { count, ...(params || {}) };
  for (const key in replacements) {
    text = text.split("{" + key + "}").join(String(replacements[key]));
  }
  return text;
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
  tPlural,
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
  Tabs,
  useHashTab,
  confirm: confirmDialog,
  Modal,
  modal,
  lightbox,
  Skeleton,
  SkeletonText,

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
  tPlural,
  PLURAL_KEY_SEPARATOR,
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
  Tabs,
  useHashTab,
  confirmDialog as confirm,
  Modal,
  modal,
  lightbox,
  Skeleton,
  SkeletonText,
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
