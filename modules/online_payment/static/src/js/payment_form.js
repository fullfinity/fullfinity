/**
 * Payment Form Component
 *
 * A reusable payment component for portal and website modules.
 * Supports multiple payment providers with different integration types.
 *
 * Usage in Jinja2 template:
 *   <div data-component="PaymentForm"
 *        data-props='{"documentId": 123, "documentModel": "FinancialDocument", "amount": 500.00}'
 *   ></div>
 *
 * Or programmatically:
 *   fullfinity.mount('PaymentForm', element, { documentId: 123, documentModel: 'FinancialDocument', amount: 500 });
 */

// Import from framework - this ensures proper ES module loading order
import {
  registry,
  useState,
  useEffect,
  html
} from '/core/static/src/js/framework.js';

(function() {

  /**
   * Main Payment Form Component
   *
   * Props:
   * - documentId: ID of the document to pay for
   * - documentModel: Model name (default: 'FinancialDocument')
   * - amount: Payment amount (required)
   * - currency: Currency code (optional, for display)
   * - onSuccess: Callback function on successful payment
   * - onError: Callback function on payment error
   * - onCancel: Callback function on payment cancellation
   * - allowProviderSelection: Show provider selection (default: true)
   * - preferredProvider: ID of preferred provider (optional)
   */
  registry.component('PaymentForm', function(props) {
    const {
      documentId,
      documentModel = 'FinancialDocument',
      amount,
      currency = '',
      onSuccess,
      onError,
      onCancel,
      allowProviderSelection = true,
      preferredProvider = null,
    } = props;

    const [providers, setProviders] = useState([]);
    const [selectedProvider, setSelectedProvider] = useState(null);
    const [loading, setLoading] = useState(true);
    const [processing, setProcessing] = useState(false);
    const [error, setError] = useState(null);
    const [transaction, setTransaction] = useState(null);

    // Fetch available providers on mount
    useEffect(() => {
      fetchProviders();
    }, [documentId, documentModel]);

    async function fetchProviders() {
      setLoading(true);
      setError(null);

      try {
        const params = new URLSearchParams({
          document_id: documentId,
          model: documentModel,
        });

        const response = await fetch(`/api/online_payment/integrations?${params}`);
        const data = await response.json();

        if (!response.ok) {
          throw new Error(data.detail || 'Failed to load payment methods');
        }

        setProviders(data.integrations || []);

        // Auto-select if only one provider or preferred provider
        if (preferredProvider) {
          const preferred = data.integrations.find(p => p.id === preferredProvider);
          if (preferred) {
            setSelectedProvider(preferred);
          }
        } else if (data.integrations.length === 1) {
          setSelectedProvider(data.integrations[0]);
        }
      } catch (e) {
        setError(e.message);
        if (onError) onError(e);
      } finally {
        setLoading(false);
      }
    }

    async function initiatePayment() {
      if (!selectedProvider) {
        setError('Please select a payment method');
        return;
      }

      setProcessing(true);
      setError(null);

      try {
        const response = await fetch('/api/online_payment/initiate', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            integration_id: selectedProvider.id,
            document_id: documentId,
            model: documentModel,
            amount: amount,
            return_path: window.location.pathname,
          }),
        });

        const data = await response.json();

        if (!response.ok) {
          throw new Error(data.detail || 'Failed to initiate payment');
        }

        setTransaction(data);

        // Handle based on integration type
        const integrationType = data.integration_type;

        if (integrationType === 'Redirect' || integrationType === 'Hosted Checkout') {
          // Redirect to external payment page
          window.location.href = data.redirect_url || data.checkout_url;
          return;
        }

        if (integrationType === 'Embedded JS') {
          // Load provider-specific JS and show form
          await loadProviderScript(selectedProvider, data.client_config);
        }

        if (integrationType === 'QR Code') {
          // QR code is displayed in the UI
          // Start polling for status
          startStatusPolling(data.transaction_id);
        }

      } catch (e) {
        setError(e.message);
        if (onError) onError(e);
        setProcessing(false);
      }
    }

    async function loadProviderScript(provider, clientConfig) {
      // Get the module identifier to determine which payment SDK to load
      const moduleId = (provider.module_identifier || '').replace('payment_', '').toLowerCase();

      // Provider-specific script loading
      const scriptLoaders = {
        stripe: () => loadStripe(clientConfig),
        razorpay: () => loadRazorpay(clientConfig),
        // Add more providers as needed
      };

      const loader = scriptLoaders[moduleId];
      if (loader) {
        await loader();
      } else {
        setError(`Unsupported embedded payment method: ${moduleId}`);
        setProcessing(false);
      }
    }

    async function loadStripe(config) {
      // Load Stripe.js if not already loaded
      if (!window.Stripe) {
        await loadScript('https://js.stripe.com/v3/');
      }

      const stripe = window.Stripe(config.publishable_key);

      // Create payment element
      const elements = stripe.elements({
        clientSecret: config.client_secret,
      });

      const paymentElement = elements.create('payment');

      // Mount to container
      const container = document.getElementById('payment-element-container');
      if (container) {
        paymentElement.mount(container);
      }

      // Store for later submission
      window._stripePayment = { stripe, elements };
      setProcessing(false);
    }

    async function loadRazorpay(config) {
      // Load Razorpay SDK if not already loaded
      if (!window.Razorpay) {
        await loadScript('https://checkout.razorpay.com/v1/checkout.js');
      }

      const options = {
        key: config.key_id,
        amount: amount * 100, // Razorpay uses paise
        currency: currency || 'INR',
        name: 'Payment',
        order_id: config.order_id,
        handler: function(response) {
          // Payment successful
          handlePaymentSuccess(response);
        },
        modal: {
          ondismiss: function() {
            setProcessing(false);
            if (onCancel) onCancel();
          }
        }
      };

      const rzp = new window.Razorpay(options);
      rzp.open();
    }

    function loadScript(src) {
      return new Promise((resolve, reject) => {
        const script = document.createElement('script');
        script.src = src;
        script.onload = resolve;
        script.onerror = reject;
        document.head.appendChild(script);
      });
    }

    function startStatusPolling(transactionId) {
      const interval = setInterval(async () => {
        try {
          const response = await fetch(`/api/online_payment/transaction/${transactionId}`);
          const data = await response.json();

          if (data.state === 'Captured') {
            clearInterval(interval);
            handlePaymentSuccess(data);
          } else if (data.state === 'Failed' || data.state === 'Cancelled') {
            clearInterval(interval);
            setError(data.error_message || 'Payment failed');
            setProcessing(false);
            if (onError) onError(new Error(data.error_message || 'Payment failed'));
          }
        } catch (e) {
          // Continue polling on error
        }
      }, 3000); // Poll every 3 seconds

      // Stop polling after 10 minutes
      setTimeout(() => clearInterval(interval), 10 * 60 * 1000);
    }

    function handlePaymentSuccess(response) {
      setProcessing(false);
      setError(null);
      if (onSuccess) onSuccess(response);
    }

    async function submitStripePayment() {
      if (!window._stripePayment) return;

      setProcessing(true);
      const { stripe, elements } = window._stripePayment;

      try {
        const { error } = await stripe.confirmPayment({
          elements,
          confirmParams: {
            return_url: `${window.location.origin}/api/online_payment/return?txn=${transaction.reference}`,
          },
        });

        if (error) {
          setError(error.message);
          setProcessing(false);
          if (onError) onError(error);
        }
        // If successful, user is redirected by Stripe
      } catch (e) {
        setError(e.message);
        setProcessing(false);
        if (onError) onError(e);
      }
    }

    // Render
    if (loading) {
      return html`<div class="payment-loading">Loading payment options...</div>`;
    }

    if (error && !providers.length) {
      return html`
        <div class="payment-error">
          <p>${error}</p>
          <button onClick=${fetchProviders}>Try Again</button>
        </div>
      `;
    }

    if (!providers.length) {
      return html`<div class="payment-no-providers">No payment methods available.</div>`;
    }

    return html`
      <div class="payment-form">
        ${error && html`<div class="payment-error-message">${error}</div>`}

        ${allowProviderSelection && providers.length > 1 && html`
          <div class="payment-providers">
            <h4>Select Payment Method</h4>
            ${providers.map(provider => html`
              <button
                key=${provider.id}
                class=${`payment-provider-btn ${selectedProvider?.id === provider.id ? 'selected' : ''}`}
                onClick=${() => setSelectedProvider(provider)}
                disabled=${processing}
              >
                ${provider.display_icon && html`
                  <img src=${provider.display_icon} alt=${provider.name} class="provider-icon" />
                `}
                <span>${provider.display_name || provider.name}</span>
              </button>
            `)}
          </div>
        `}

        ${selectedProvider && html`
          <div class="payment-amount">
            <span>Amount:</span>
            <strong>${currency} ${amount?.toFixed(2)}</strong>
          </div>
        `}

        ${transaction?.integration_type === 'Embedded JS' && html`
          <div id="payment-element-container" class="payment-element"></div>
        `}

        ${transaction?.integration_type === 'QR Code' && html`
          <div class="payment-qr">
            <p>Scan to pay:</p>
            ${transaction.qr_image_url && html`
              <img src=${transaction.qr_image_url} alt="Payment QR Code" />
            `}
            ${!transaction.qr_image_url && transaction.qr_data && html`
              <code>${transaction.qr_data}</code>
            `}
            <p class="qr-status">Waiting for payment...</p>
          </div>
        `}

        <div class="payment-actions">
          ${!transaction && selectedProvider && html`
            <button
              class="payment-btn primary"
              onClick=${initiatePayment}
              disabled=${processing}
            >
              ${processing ? 'Processing...' : `Pay ${currency} ${amount?.toFixed(2)}`}
            </button>
          `}

          ${transaction?.integration_type === 'Embedded JS' && window._stripePayment && html`
            <button
              class="payment-btn primary"
              onClick=${submitStripePayment}
              disabled=${processing}
            >
              ${processing ? 'Processing...' : 'Complete Payment'}
            </button>
          `}

          ${onCancel && html`
            <button
              class="payment-btn secondary"
              onClick=${onCancel}
              disabled=${processing}
            >
              Cancel
            </button>
          `}
        </div>
      </div>
    `;
  });

  /**
   * Provider Loader Component
   *
   * Dynamically loads provider-specific JavaScript SDKs.
   * Used internally by PaymentForm.
   */
  registry.component('ProviderLoader', function({ providerType, config, onReady, onError }) {
    useEffect(() => {
      loadProviderSDK(providerType, config)
        .then(() => onReady && onReady())
        .catch(e => onError && onError(e));
    }, [providerType]);

    return html`<div class="provider-loading">Loading ${providerType}...</div>`;
  });

  /**
   * Load a provider's SDK
   */
  async function loadProviderSDK(providerType, config) {
    const sdkUrls = {
      stripe: 'https://js.stripe.com/v3/',
      razorpay: 'https://checkout.razorpay.com/v1/checkout.js',
      paypal: 'https://www.paypal.com/sdk/js',
      square: 'https://web.squarecdn.com/v1/square.js',
    };

    const url = sdkUrls[providerType.toLowerCase()];
    if (!url) {
      throw new Error(`Unknown provider SDK: ${providerType}`);
    }

    // Check if already loaded
    if (providerType.toLowerCase() === 'stripe' && window.Stripe) return;
    if (providerType.toLowerCase() === 'razorpay' && window.Razorpay) return;
    if (providerType.toLowerCase() === 'paypal' && window.paypal) return;
    if (providerType.toLowerCase() === 'square' && window.Square) return;

    return new Promise((resolve, reject) => {
      const script = document.createElement('script');
      script.src = url;
      script.onload = resolve;
      script.onerror = () => reject(new Error(`Failed to load ${providerType} SDK`));
      document.head.appendChild(script);
    });
  }

  // =========================================================================
  // PaymentButton Component (for Portal)
  // =========================================================================

  /**
   * Pay Now Button Component for Portal
   *
   * A simple button that initiates payment flow for invoices or quotes.
   * Shows provider selection modal if multiple providers are available.
   * Supports editable amount with max limit for quotes.
   *
   * Usage in Jinja2 template:
   *   <div data-component="PaymentButton"
   *        data-props='{"documentId": 123, "documentType": "invoices", "amount": 500.00, "currency": "USD"}'
   *   ></div>
   *
   * For editable amount (quotes):
   *   <div data-component="PaymentButton"
   *        data-props='{"documentId": 123, "documentType": "quotes", "amount": 500.00, "maxAmount": 500.00, "editableAmount": true, "currency": "USD"}'
   *   ></div>
   */
  registry.component('PaymentButton', function(props) {
    const {
      documentId,
      documentType = 'invoices',
      documentModel = 'FinancialDocument',
      amount: initialAmount,
      maxAmount: initialMaxAmount,
      editableAmount = false,
      currency = '',
      label = 'Pay Now',
      buttonClass = 'portal-btn portal-btn-primary',
    } = props;

    const [loading, setLoading] = useState(false);
    const [showModal, setShowModal] = useState(false);
    const [integrations, setIntegrations] = useState([]);
    const [error, setError] = useState(null);
    const [paymentAmount, setPaymentAmount] = useState(initialAmount);
    const [maxAmount, setMaxAmount] = useState(initialMaxAmount || initialAmount);
    const [canEditAmount, setCanEditAmount] = useState(editableAmount);
    const [model, setModel] = useState(documentModel);

    async function handleClick() {
      setLoading(true);
      setError(null);

      try {
        // Call the action endpoint with amount parameter
        const body = canEditAmount ? { amount: paymentAmount } : {};
        const response = await fetch(`/portal/${documentType}/${documentId}/action/action_pay_online`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
        });

        const result = await response.json();

        // Handle redirect response (single provider case)
        if (response.redirected) {
          window.location.href = response.url;
          return;
        }

        // Handle URL redirect
        if (result.type === 'url' && result.url) {
          window.location.href = result.url;
          return;
        }

        // Handle payment selection (multiple providers)
        if (result.type === 'payment_selection') {
          setIntegrations(result.integrations || []);
          // Update amount info from response
          if (result.amount !== undefined) {
            setPaymentAmount(result.amount);
          }
          if (result.max_amount !== undefined) {
            setMaxAmount(result.max_amount);
          }
          if (result.editable_amount !== undefined) {
            setCanEditAmount(result.editable_amount);
          }
          if (result.document_model) {
            setModel(result.document_model);
          }
          setShowModal(true);
          setLoading(false);
          return;
        }

        // Handle payment initiated (for embedded JS, etc.)
        if (result.type === 'payment_initiated') {
          // For redirect types
          if (result.redirect_url || result.checkout_url) {
            window.location.href = result.redirect_url || result.checkout_url;
            return;
          }
          // Other types would need additional handling
          setLoading(false);
          return;
        }

        // Handle error
        if (result.detail || result.error) {
          throw new Error(result.detail || result.error);
        }

        setLoading(false);
      } catch (e) {
        setError(e.message || 'Payment failed. Please try again.');
        setLoading(false);
        window.fullfinity?.toast?.error(e.message || 'Payment failed');
      }
    }

    function handleAmountChange(e) {
      const value = parseFloat(e.target.value) || 0;
      // Cap at max amount
      setPaymentAmount(Math.min(value, maxAmount));
    }

    async function selectProvider(integrationId) {
      // Validate amount
      if (paymentAmount <= 0) {
        setError('Payment amount must be greater than zero.');
        return;
      }
      if (paymentAmount > maxAmount) {
        setError(`Payment amount cannot exceed ${currency} ${maxAmount.toFixed(2)}`);
        return;
      }

      setLoading(true);
      setError(null);

      try {
        // Initiate payment with selected provider
        const response = await fetch('/api/online_payment/initiate', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            integration_id: integrationId,
            document_id: documentId,
            model: model,
            amount: paymentAmount,
            return_path: window.location.pathname,
          }),
        });

        const result = await response.json();

        if (!response.ok) {
          throw new Error(result.detail || 'Failed to initiate payment');
        }

        // Handle redirect
        const redirectUrl = result.redirect_url || result.checkout_url;
        if (redirectUrl) {
          window.location.href = redirectUrl;
          return;
        }

        // For other integration types
        setShowModal(false);
        setLoading(false);

      } catch (e) {
        setError(e.message);
        setLoading(false);
        window.fullfinity?.toast?.error(e.message || 'Payment failed');
      }
    }

    function closeModal() {
      setShowModal(false);
      setLoading(false);
      setError(null);
    }

    return html`
      <button
        class="${buttonClass}"
        onClick=${handleClick}
        disabled=${loading}
      >
        ${loading ? html`
          <i class="bi bi-hourglass-split"></i> Processing...
        ` : html`
          <i class="bi bi-credit-card"></i> ${label}
        `}
      </button>

      ${showModal && html`
        <div class="portal-modal" style="display: flex;">
          <div class="portal-modal-backdrop" onClick=${closeModal}></div>
          <div class="portal-modal-content" style="max-width: 400px;">
            <div class="portal-modal-header">
              <h3 class="portal-modal-title">${integrations.length > 0 ? 'Select Payment Method' : 'Payment'}</h3>
              <button type="button" class="portal-modal-close" onClick=${closeModal}>&times;</button>
            </div>
            <div class="portal-modal-body">
              ${error && html`
                <div class="portal-sign-error" style="display: flex; margin-bottom: 1rem;">
                  ${error}
                </div>
              `}

              ${canEditAmount ? html`
                <div style="margin-bottom: 1rem;">
                  <label style="display: block; margin-bottom: 0.5rem; color: var(--portal-text-muted); font-size: 0.875rem;">
                    Payment Amount
                  </label>
                  <div style="display: flex; align-items: center; gap: 0.5rem;">
                    <span style="font-weight: 500;">${currency}</span>
                    <input
                      type="number"
                      class="portal-input"
                      style="flex: 1; padding: 0.625rem; border: 1px solid var(--portal-border); border-radius: 6px; font-size: 1rem;"
                      value=${paymentAmount}
                      min="0.01"
                      max=${maxAmount}
                      step="0.01"
                      onInput=${handleAmountChange}
                    />
                  </div>
                  <p style="margin-top: 0.375rem; font-size: 0.75rem; color: var(--portal-text-muted);">
                    Maximum: ${currency} ${maxAmount?.toFixed?.(2) || maxAmount}
                  </p>
                </div>
              ` : html`
                <p style="margin-bottom: 1rem; color: var(--portal-text-muted);">
                  Amount: <strong>${currency} ${paymentAmount?.toFixed?.(2) || paymentAmount}</strong>
                </p>
              `}

              <div class="payment-providers" style="display: flex; flex-direction: column; gap: 0.5rem;">
                ${integrations.map(provider => html`
                  <button
                    key=${provider.id}
                    class="portal-btn portal-btn-secondary"
                    style="justify-content: flex-start; text-align: left; padding: 0.875rem 1rem;"
                    onClick=${() => selectProvider(provider.id)}
                    disabled=${loading}
                  >
                    <i class="bi bi-credit-card" style="margin-right: 0.5rem;"></i>
                    ${provider.display_name || provider.name}
                  </button>
                `)}
              </div>
            </div>
            <div class="portal-modal-footer">
              <button type="button" class="portal-btn portal-btn-secondary" onClick=${closeModal}>
                Cancel
              </button>
            </div>
          </div>
        </div>
      `}
    `;
  });

})();
