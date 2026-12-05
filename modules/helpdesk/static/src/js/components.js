// Helpdesk portal islands, built on the shared window.fullfinity framework (Preact + htm).
//
//   - HelpdeskTicketForm: the portal's "New Support Request" form.
//
// Posts JSON to the portal's OWN access-controlled route (the `createUrl` prop, which is
// the PortalAction's declared create_url) — deliberately NOT the generic /api/execute
// endpoint, which would bypass portal contact-scoping. Same rule the portal's PortalAction
// island follows.
//
// Every visible string arrives pre-translated in `labels`: t() is a server-side helper that
// reads the request's language, and there is no dictionary in the browser to look one up in.

import { registry, html, useState } from '/core/static/src/js/framework.js';

registry.component('HelpdeskTicketForm', function (props) {
  const { createUrl, cancelUrl, types = [], priorities = [], labels = {} } = props;

  const [values, setValues] = useState({
    name: '',
    description: '',
    // The install's own first priority, so the default is whatever the model offers rather
    // than a string duplicated here that a new choice would silently strip out.
    priority: priorities[0] || '',
    ticket_type: '',
  });
  const [error, setError] = useState(null);      // { message, field }
  const [busy, setBusy] = useState(false);

  function set(field, value) {
    setValues((current) => ({ ...current, [field]: value }));
    // Clear the message the moment they act on it — an error still sitting under a box the
    // customer has since fixed reads as a second, unrelated complaint.
    setError((current) => (current && current.field === field ? null : current));
  }

  async function submit(event) {
    event.preventDefault();
    if (busy) return;

    // Checked here as well as on the server: this is the half that costs no round trip.
    // The server repeats both — a form is a door, not the guard.
    if (!values.name.trim()) {
      setError({ message: labels.subjectRequired, field: 'name' });
      return;
    }
    if (!values.description.trim()) {
      setError({ message: labels.descriptionRequired, field: 'description' });
      return;
    }

    setBusy(true);
    setError(null);
    try {
      const response = await fetch(createUrl, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'same-origin',
        body: JSON.stringify(values),
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) {
        setError({ message: data.error || labels.failed, field: data.field || null });
        setBusy(false);
        return;
      }
      // Straight to the thread the ticket landed on. Deliberately NOT resetting busy first:
      // the navigation is in flight and re-enabling the button invites a second ticket.
      window.location.assign(data.redirect || cancelUrl);
    } catch (e) {
      setError({ message: labels.failed, field: null });
      setBusy(false);
    }
  }

  const invalid = (field) => (error && error.field === field ? ' is-invalid' : '');

  return html`
    <form class="portal-form" onSubmit=${submit} noValidate>
      ${error && !error.field && html`
        <div class="alert alert-danger" role="alert">${error.message}</div>`}

      <div class="row g-3">
        <div class="col-12">
          <label class="form-label" for="ff-ticket-subject">${labels.subject}</label>
          <input type="text" id="ff-ticket-subject" class=${'form-control' + invalid('name')}
                 maxlength="255" autofocus value=${values.name}
                 onInput=${(e) => set('name', e.target.value)} />
          ${error && error.field === 'name' && html`
            <div class="invalid-feedback d-block">${error.message}</div>`}
        </div>

        ${types.length > 0 && html`
          <div class="col-md-6">
            <label class="form-label" for="ff-ticket-type">${labels.type}</label>
            <select id="ff-ticket-type" class="form-select" value=${values.ticket_type}
                    onChange=${(e) => set('ticket_type', e.target.value)}>
              <option value="">${labels.typeUnsure}</option>
              ${types.map((type) => html`
                <option value=${String(type.id)}>${type.name}</option>`)}
            </select>
          </div>`}

        <div class="col-md-6">
          <label class="form-label" for="ff-ticket-priority">${labels.priority}</label>
          <select id="ff-ticket-priority" class="form-select" value=${values.priority}
                  onChange=${(e) => set('priority', e.target.value)}>
            ${priorities.map((choice) => html`
              <option value=${choice}>${choice}</option>`)}
          </select>
        </div>

        <div class="col-12">
          <label class="form-label" for="ff-ticket-description">${labels.description}</label>
          <textarea id="ff-ticket-description" rows="5"
                    class=${'form-control' + invalid('description')} value=${values.description}
                    onInput=${(e) => set('description', e.target.value)}></textarea>
          ${error && error.field === 'description'
            ? html`<div class="invalid-feedback d-block">${error.message}</div>`
            : html`<small class="text-muted">${labels.descriptionHint}</small>`}
        </div>
      </div>

      <div class="mt-3 d-flex gap-2">
        <button type="submit" class="portal-btn portal-btn-primary" disabled=${busy} aria-busy=${busy}>
          ${busy ? labels.submitting : labels.submit}
        </button>
        <a href=${cancelUrl} class="portal-btn portal-btn-secondary">${labels.cancel}</a>
      </div>
    </form>`;
});
