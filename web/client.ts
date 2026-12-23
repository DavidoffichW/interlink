type Person = { id: string; name: string; bio: string; online: boolean };
type Me = Person & { timezone: string };
type Channel = { id: string; peer: Person; preview: string | null; pending: number };
type Message = { id: number; conversation: string; sender: string; text: string; sent: string };
type Appointment = {
  id: string; title: string; starts: string; minutes: number; proposer: string;
  status: "proposed" | "accepted" | "declined"; invitation_consent: number;
};
type HistoryPage = { messages: Message[]; older: number | null };
type Live =
  | { type: "ready" }
  | { type: "presence"; user: string; online: boolean }
  | { type: "message"; message: Message }
  | { type: "appointment"; channel: string }
  | { type: "conversation" };
type Options = { local: string[]; google: boolean; calendar: boolean };

function node<T extends HTMLElement>(id: string): T {
  const element = document.getElementById(id);
  if (!element) throw new Error("Missing interface control.");
  return element as T;
}

function make<K extends keyof HTMLElementTagNameMap>(tag: K, className = "", text = "") {
  const element = document.createElement(tag);
  element.className = className;
  element.textContent = text;
  return element;
}

function button(label: string, action: () => void, primary = false) {
  const control = make("button", primary ? "primary" : "", label);
  control.type = "button";
  control.onclick = action;
  return control;
}

class RequestError extends Error {
  constructor(public status: number, detail: string) { super(detail); }
}

const contextHeader = "X-Interlink-Context";
const browserChange = "interlink-auth-change";
const rememberedChannel = "interlink-conversation";
class StaleView extends Error {}

async function api<T>(path: string, data?: object, method = "POST", binary = false): Promise<T> {
  const previous = browserSession;
  const bound = path.startsWith("/api/") || path === "/auth/logout";
  if (bound && !context) throw new StaleView();
  const headers = new Headers();
  if (bound) headers.set(contextHeader, context);
  if (data !== undefined) headers.set("Content-Type", "application/json");
  let response: Response;
  try {
    response = await fetch(path, data === undefined ? { headers, signal: previous.signal } : {
      method, headers, body: JSON.stringify(data), signal: previous.signal,
    });
  } catch (error) {
    if (previous.signal.aborted) throw new StaleView();
    throw error;
  }
  if (previous.signal.aborted) throw new StaleView();
  if (bound && (response.status === 401 || response.headers.has("X-Interlink-Context-Changed"))) {
    changedSession();
    throw new StaleView();
  }
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    if (previous.signal.aborted) throw new StaleView();
    throw new RequestError(response.status, body.detail ?? "The request could not be completed.");
  }
  const result = await (binary ? response.blob() : response.json());
  if (previous.signal.aborted) throw new StaleView();
  return result as T;
}

function errorText(error: unknown) {
  return error instanceof RequestError ? error.message : "Could not reach Interlink. Try again.";
}

let noticeTimer = 0;
function report(error: unknown) {
  if (!(error instanceof StaleView)) notice(errorText(error), true);
}

function notice(text: string, persistent = false) {
  window.clearTimeout(noticeTimer);
  const region = node("notice");
  region.textContent = text;
  region.hidden = !text;
  if (text && !persistent) noticeTimer = window.setTimeout(() => { region.hidden = true; }, 4500);
}

const submissions = new WeakMap<HTMLFormElement, symbol>();

function resetForm(id: string) {
  const form = node<HTMLFormElement>(id);
  submissions.delete(form);
  form.reset();
  form.querySelector(".field-error")?.remove();
  const button = form.querySelector<HTMLButtonElement>("button[type=submit]");
  if (button) button.disabled = false;
}

async function submit(form: HTMLFormElement, work: (valid: () => boolean) => Promise<void>) {
  const ticket = Symbol();
  submissions.set(form, ticket);
  const valid = () => submissions.get(form) === ticket;
  form.querySelector(".field-error")?.remove();
  const control = form.querySelector<HTMLButtonElement>("button[type=submit]");
  if (control) control.disabled = true;
  try { await work(valid); }
  catch (error) {
    if (!valid() || error instanceof StaleView) return;
    const feedback = make("p", "field-error", errorText(error));
    feedback.setAttribute("role", "alert");
    if (form.closest("dialog")) form.append(feedback);
    else notice(feedback.textContent ?? "", true);
  } finally {
    if (valid()) {
      submissions.delete(form);
      if (control) control.disabled = false;
    }
  }
}

const messages = new Map<number, Message>();
let appointments: Appointment[] = [];
let account: Me | undefined;
let context = "";
let browserSession = new AbortController();
let checking: AbortController | undefined;
let proposalChannel = "";
let peopleView = 0;
let options: Options;
let channels: Channel[] = [];
let current = "";
let older: number | null = null;
let generation = 0;
let directoryTimer = 0;
let appointmentRevision = 0;
let socket: WebSocket | undefined;
let retry = 350;
let reconnectTimer = 0;

const dialog = (id: string) => node<HTMLDialogElement>(id);
const activeChannel = () => channels.find((channel) => channel.id === current);
const chatPath = (id: string) => "/api/conversations/" + id;
const time = (value: string, style: Intl.DateTimeFormatOptions) =>
  new Intl.DateTimeFormat(undefined, { ...style, timeZone: account?.timezone ?? "UTC" }).format(new Date(value));

function avatar(person: Person) {
  const initials = person.name.split(/\s+/u).slice(0, 2).map(part => Array.from(part)[0] ?? "").join("");
  const icon = make("span", "avatar" + (person.online ? " online" : ""), initials.toUpperCase());
  icon.setAttribute("aria-hidden", "true");
  return icon;
}

function drawChannels() {
  const root = node("channels");
  const focused = (document.activeElement as HTMLElement | null)?.dataset.channel;
  const items = channels.map(channel => {
    const peer = channel.peer;
    const control = button("", () => { void pick(channel.id).catch(report); });
    control.className = "channel";
    control.dataset.channel = channel.id;
    control.title = peer.name;
    control.setAttribute("aria-current", String(current === channel.id));
    control.setAttribute("aria-label", peer.name + (peer.online ? ", online" : ", offline") +
      (channel.pending ? ", " + pendingLabel(channel.pending) : ""));
    const text = make("span", "channel-text");
    text.append(make("strong", "", peer.name), make("span", "preview", channel.preview ?? "Conversation opened"));
    control.append(avatar(peer), text);
    if (channel.pending) control.append(make("span", "pending", String(channel.pending)));
    return control;
  });
  root.replaceChildren(...(items.length ? items : [make("p", "subtle", "Your conversations will appear here.")]));
  if (focused) items.find(item => item.dataset.channel === focused)?.focus();
  const active = activeChannel();
  const details = node("details");
  details.textContent = active?.pending ? "Details (" + active.pending + ")" : "Details";
  details.setAttribute("aria-label", active?.pending ? "Details, " + pendingLabel(active.pending) : "Details");
  const peer = active?.peer;
  if (!peer) return;
  const label = make("div");
  const name = make("strong", "", peer.name);
  name.title = peer.name;
  label.append(name, make("span", "subtle", peer.online ? "Online" : "Offline"));
  node("peer").replaceChildren(avatar(peer), label);
}

function pendingLabel(count: number) {
  return count + (count === 1 ? " appointment needs your response" : " appointments need your response");
}

let directoryRevision = 0;
async function refreshChannels() {
  const revision = ++directoryRevision;
  const result = await api<Channel[]>("/api/conversations");
  if (revision !== directoryRevision) return;
  channels = result;
  drawChannels();
}

function queueChannels() {
  window.clearTimeout(directoryTimer);
  directoryTimer = window.setTimeout(() => { void refreshChannels().catch(() => {}); }, 120);
}

function drawMessages(scroll: boolean) {
  const root = node("messages");
  const ordered = [...messages.values()].sort((a, b) => a.id - b.id);
  root.replaceChildren(...ordered.map((message, index) => {
    const currentTime = Date.parse(message.sent);
    const previous = ordered[index - 1];
    const grouped = previous?.sender === message.sender &&
      currentTime - Date.parse(previous.sent) < 5 * 60_000;
    const mine = message.sender === account?.id;
    const row = make("article", "message" + (mine ? " mine" : "") + (grouped ? "" : " group-start"));
    const bubble = make("p", "bubble", message.text);
    const sender = mine ? "You" : activeChannel()?.peer.name ?? "Participant";
    bubble.prepend(make("span", "sr", sender + " wrote: "));
    row.append(bubble);
    if (!grouped) {
      const stamp = make("time", "", time(message.sent, { dateStyle: "medium", timeStyle: "short" }));
      stamp.dateTime = message.sent;
      row.append(stamp);
    }
    return row;
  }));
  node("older").hidden = older === null;
  if (scroll) node("scrollback").scrollTop = node("scrollback").scrollHeight;
}

async function loadHistory(id: string, cursor: number | null = null) {
  const ticket = generation;
  const history = await api<HistoryPage>(chatPath(id) + "/messages" + (cursor ? "?before=" + cursor : ""));
  if (current !== id || ticket !== generation) return;
  const scroller = node("scrollback");
  const offset = scroller.scrollHeight - scroller.scrollTop;
  for (const message of history.messages) messages.set(message.id, message);
  older = history.older;
  drawMessages(cursor === null);
  if (cursor !== null) scroller.scrollTop = scroller.scrollHeight - offset;
}

function appointmentCard(appointment: Appointment) {
  const card = make("article", "event");
  const status = { proposed: "Awaiting response", accepted: "Accepted", declined: "Declined" };
  card.append(make("span", "event-status", status[appointment.status]));
  card.append(make("h3", "", appointment.title));
  card.append(make("p", "subtle", time(appointment.starts, { dateStyle: "medium", timeStyle: "short" })));
  card.append(make("p", "subtle", appointment.minutes + " min · " + (account?.timezone ?? "UTC")));
  const actions = make("div", "event-actions");
  const showError = (error: unknown) => {
    if (error instanceof StaleView || !card.isConnected) return;
    card.querySelector(".field-error")?.remove();
    const explanation = make("p", "field-error", errorText(error));
    explanation.setAttribute("role", "alert");
    card.append(explanation);
  };
  const path = "/api/appointments/" + appointment.id;
  const channel = current;
  const ticket = generation;
  const inView = () => channel === current && ticket === generation;
  if (appointment.status === "proposed" && appointment.proposer !== account?.id) {
    const permission = make("label");
    const checkbox = make("input");
    checkbox.type = "checkbox";
    permission.append(checkbox, " Allow the proposer to send me a Google Calendar invitation");
    if (options.calendar) actions.append(permission);
    for (const action of ["accepted", "declined"] as const) {
      const decision = button(action === "accepted" ? "Accept" : "Decline", () => {
        decision.disabled = true;
        void api(path + "/decision", { status: action, invitation_consent: action === "accepted" && checkbox.checked })
          .then(() => {
            queueChannels();
            if (inView()) return refreshAppointments(channel);
          })
          .catch(error => { showError(error); decision.disabled = false; });
      }, action === "accepted");
      actions.append(decision);
    }
  }
  if (appointment.status === "accepted") {
    const download = make("a", "", "Download .ics");
    download.href = path + "/calendar.ics";
    download.onclick = event => {
      event.preventDefault();
      void api<Blob>(path + "/calendar.ics", undefined, "GET", true).then(file => {
        if (!inView()) return;
        const url = URL.createObjectURL(file);
        const save = make("a");
        save.href = url;
        save.download = "appointment.ics";
        save.click();
        window.setTimeout(() => URL.revokeObjectURL(url), 1000);
      }).catch(showError);
    };
    actions.append(download);
    if (options.calendar) {
      const create = (invite: boolean) => {
        void api<{ url: string }>(path + "/google", { invite })
          .then(result => { if (inView()) location.assign(result.url); }).catch(showError);
      };
      actions.append(button("Add to Google Calendar", () => create(false)));
      if (appointment.invitation_consent && appointment.proposer === account?.id) {
        actions.append(button("Add and send invitation", () => {
          if (window.confirm("Add the appointment to your calendar and invite the recipient?")) create(true);
        }));
      }
    }
  }
  card.append(actions);
  return card;
}

function drawDetails(root: HTMLElement) {
  root.replaceChildren();
  const peer = activeChannel()?.peer;
  if (!peer) return;
  const summary = make("div", "context-summary");
  summary.append(make("h2", "", peer.name));
  if (peer.bio) summary.append(make("p", "subtle", peer.bio));
  root.append(summary, make("h2", "", "Appointments"));
  if (!appointments.length) root.append(make("p", "subtle", "No appointments yet."));
  else root.append(...appointments.map(appointmentCard));
}

function drawContext() {
  drawDetails(node("sidebar-details"));
  if (dialog("details-dialog").open) drawDetails(node("dialog-details"));
}

async function refreshAppointments(id: string) {
  const ticket = ++appointmentRevision;
  const result = await api<Appointment[]>(chatPath(id) + "/appointments");
  if (current !== id || ticket !== appointmentRevision) return;
  appointments = result;
  drawContext();
}

async function pick(id: string) {
  ++generation;
  current = id;
  sessionStorage.setItem(rememberedChannel, (account?.id ?? "") + ":" + id);
  closeProposal();
  dialog("details-dialog").close();
  node("dialog-details").replaceChildren();
  older = null;
  messages.clear();
  appointments = [];
  resetForm("compose");
  node("workspace").classList.add("active");
  node("empty").hidden = true;
  node("conversation").hidden = false;
  drawChannels();
  drawMessages(true);
  drawContext();
  const ticket = generation;
  try {
    await Promise.all([loadHistory(id), refreshAppointments(id)]);
    if (id === current && ticket === generation) node("message").focus({ preventScroll: true });
  } catch (error) {
    if (id === current && ticket === generation && !(error instanceof StaleView)) {
      clearThread();
      report(error);
    }
  }
}

function closeProposal() {
  proposalChannel = "";
  dialog("appointment-dialog").close();
  resetForm("propose");
  node<HTMLInputElement>("starts").setCustomValidity("");
}

function clearThread() {
  ++generation;
  ++appointmentRevision;
  current = "";
  older = null;
  messages.clear();
  appointments = [];
  sessionStorage.removeItem(rememberedChannel);
  closeProposal();
  dialog("details-dialog").close();
  resetForm("compose");
  for (const id of ["messages", "peer", "sidebar-details", "dialog-details"]) node(id).replaceChildren();
  node("workspace").classList.remove("active");
  node("conversation").hidden = true;
  node("empty").hidden = false;
  node("older").hidden = true;
  node("details").textContent = "Details";
  node("details").removeAttribute("aria-label");
}

function closeSocket() {
  const previous = socket;
  socket = undefined;
  previous?.close();
  window.clearTimeout(reconnectTimer);
}

function clearAccount() {
  browserSession.abort();
  browserSession = new AbortController();
  closeSocket();
  account = undefined;
  context = "";
  channels = [];
  retry = 350;
  ++peopleView;
  ++directoryRevision;
  window.clearTimeout(directoryTimer);
  clearThread();
  resetForm("edit-profile");
  for (const modal of document.querySelectorAll("dialog")) modal.close();
  for (const id of ["channels", "people", "identities"]) node(id).replaceChildren();
  for (const id of ["workspace", "account", "signin"]) node(id).hidden = true;
  notice("");
}

function notifyTabs() {
  localStorage.setItem(browserChange, String(Date.now()) + ":" + String(Math.random()));
}

function changedSession() {
  checking?.abort();
  clearAccount();
  void reconcile();
}

function connect() {
  if (!context || socket || document.hidden) return;
  const scheme = location.protocol === "https:" ? "wss:" : "ws:";
  const connection = new WebSocket(scheme + "//" + location.host + "/live");
  const session = browserSession;
  const expected = context;
  socket = connection;
  connection.onopen = () => {
    if (socket === connection && !session.signal.aborted) connection.send(expected);
  };
  connection.onmessage = ({ data }) => {
    if (socket !== connection || session.signal.aborted) return;
    const event = JSON.parse(data) as Live;
    if (event.type === "ready") {
      if (retry > 350) notice("");
      retry = 350;
      void refreshChannels().catch(report);
      if (current) {
        const channel = current;
        void loadHistory(channel).catch(error => {
          if (current === channel && !(error instanceof StaleView)) { clearThread(); report(error); }
        });
        void refreshAppointments(channel).catch(report);
      }
    } else if (event.type === "message") {
      if (event.message.conversation === current) {
        const scroller = node("scrollback");
        const nearLatest = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 96;
        messages.set(event.message.id, event.message);
        drawMessages(nearLatest);
      }
      queueChannels();
    } else if (event.type === "appointment" || event.type === "conversation") {
      if (event.type === "appointment" && event.channel === current) {
        void refreshAppointments(current).catch(report);
      }
      queueChannels();
    } else if (event.type === "presence") {
      for (const channel of channels) if (channel.peer.id === event.user) channel.peer.online = event.online;
      drawChannels();
    }
  };
  connection.onclose = () => {
    if (socket !== connection) return;
    socket = undefined;
    notice("Connection lost. Reconnecting…", true);
    const delay = retry;
    retry = Math.min(retry * 2, 8000);
    void reconcile(false);
    reconnectTimer = window.setTimeout(() => { if (!socket && !document.hidden) void reconcile(); }, delay);
  };
}

function showSignIn() {
  const identities = node("identities");
  identities.replaceChildren();
  for (const name of options.local) {
    identities.append(button("Continue as " + name, () => {
      void api("/auth/local", { name }).then(() => { notifyTabs(); changedSession(); }).catch(report);
    }));
  }
  if (options.google) {
    identities.append(button("Continue with Google", () => {
      void api<{ url: string }>("/auth/google", {}).then(result => location.assign(result.url)).catch(report);
    }, true));
  }
  node("signin").hidden = false;
}

async function reconcile(reconnect = true) {
  if (!options || checking && !checking.signal.aborted) return;
  const request = new AbortController();
  let focusComposer = false;
  checking = request;
  document.body.classList.add("checking");
  try {
    const response = await fetch("/api/me", { signal: request.signal });
    if (request.signal.aborted) return;
    if (response.status === 401) {
      clearAccount();
      showSignIn();
      return;
    }
    const next = response.headers.get(contextHeader);
    if (!response.ok || !next) throw new Error("Could not verify the session.");
    const profile = await response.json() as Me;
    if (request.signal.aborted) return;
    const isNew = context !== next || account?.id !== profile.id;
    const remembered = !context ? sessionStorage.getItem(rememberedChannel) : null;
    if (isNew) clearAccount();
    account = profile;
    context = next;
    node("signin").hidden = true;
    if (isNew) {
      await refreshChannels();
      if (request.signal.aborted) return;
      node("account").hidden = false;
      node("workspace").hidden = false;
      const prefix = profile.id + ":";
      if (remembered?.startsWith(prefix)) {
        const channel = remembered.slice(prefix.length);
        if (channels.some(item => item.id === channel)) {
          await pick(channel);
          focusComposer = current === channel;
        }
      }
    }
  } catch (error) {
    if (request.signal.aborted || error instanceof StaleView) return;
    clearAccount();
    report(error);
  } finally {
    if (checking === request) {
      checking = undefined;
      if (!document.hidden) {
        document.body.classList.remove("checking");
        if (focusComposer) node("message").focus({ preventScroll: true });
      }
      if (reconnect && context) connect();
    }
  }
}

async function boot() {
  const params = new URLSearchParams(location.search);
  if (params.has("identity")) notifyTabs();
  if (params.has("identity") || params.has("calendar")) history.replaceState(null, "", "/");
  options = await api<Options>("/auth/options");
  await reconcile();
  const result = params.get("calendar");
  const calendarMessages: Record<string, string> = {
    saved: "Added to Google Calendar.",
    denied: "Calendar access was declined or expired. You can download an .ics file.",
    review: "Check the existing event in Google Calendar.",
    unavailable: "Google Calendar is unavailable. You can download an .ics file.",
  };
  if (context && result) notice(calendarMessages[result] ?? "", result !== "saved");
}

window.addEventListener("storage", event => { if (event.key === browserChange) changedSession(); });
window.addEventListener("focus", () => { if (!document.hidden) void reconcile(); });
window.addEventListener("pagehide", () => {
  document.body.classList.add("checking");
  checking?.abort();
  closeSocket();
});
window.addEventListener("pageshow", event => { if (event.persisted) void reconcile(); });
document.addEventListener("visibilitychange", () => {
  if (document.hidden) document.body.classList.add("checking");
  else void reconcile();
});

node("new").onclick = () => {
  const view = ++peopleView;
  dialog("people-dialog").showModal();
  const list = node("people");
  list.replaceChildren(make("p", "subtle", "Loading people…"));
  void api<Person[]>("/api/people").then(people => {
    if (view !== peopleView || !dialog("people-dialog").open) return;
    list.replaceChildren(...people.map(person => {
      const choose = button("", () => {
        choose.disabled = true;
        void api<{ id: string }>("/api/conversations", { peer: person.id })
          .then(async ({ id }) => {
            await refreshChannels();
            if (view !== peopleView || !dialog("people-dialog").open) return;
            dialog("people-dialog").close();
            await pick(id);
          })
          .catch(error => {
            if (view === peopleView && !(error instanceof StaleView)) {
              list.append(make("p", "field-error", errorText(error)));
              choose.disabled = false;
            }
          });
      });
      choose.className = "channel";
      choose.append(avatar(person), make("strong", "", person.name));
      return choose;
    }));
    if (!people.length) list.append(make("p", "subtle", "No other accounts are available."));
  }).catch(error => {
    if (view === peopleView && !(error instanceof StaleView)) {
      list.replaceChildren(make("p", "field-error", errorText(error)));
    }
  });
};
node("back").onclick = () => {
  node("workspace").classList.remove("active");
  document.querySelector<HTMLElement>('.channel[aria-current="true"]')?.focus();
};
node("details").onclick = () => { drawDetails(node("dialog-details")); dialog("details-dialog").showModal(); };
node("logout").onclick = () => {
  void api("/auth/logout", {}).then(() => { notifyTabs(); changedSession(); }).catch(report);
};
node("profile").onclick = () => {
  if (!account) return;
  node<HTMLInputElement>("name").value = account.name;
  node<HTMLTextAreaElement>("bio").value = account.bio;
  node<HTMLInputElement>("timezone").value = account.timezone;
  dialog("profile-dialog").showModal();
};
node<HTMLFormElement>("edit-profile").onsubmit = event => {
  event.preventDefault();
  const value = (id: string) => node<HTMLInputElement>(id).value;
  void submit(node("edit-profile"), async valid => {
    const profile = await api<Me>("/api/me", { name: value("name"), bio: value("bio"), timezone: value("timezone") }, "PATCH");
    if (!valid()) return;
    account = profile;
    dialog("profile-dialog").close();
    drawMessages(false);
    drawContext();
  });
};
node("older").onclick = () => { if (older) void loadHistory(current, older).catch(report); };
node<HTMLFormElement>("compose").onsubmit = event => {
  event.preventDefault();
  const field = node<HTMLTextAreaElement>("message");
  const text = field.value;
  const channel = current;
  void submit(node("compose"), async valid => {
    const message = await api<Message>(chatPath(channel) + "/messages", { text });
    if (valid() && channel === current) {
      messages.set(message.id, message);
      if (field.value === text) field.value = "";
      drawMessages(true);
      field.focus();
    }
  });
};
node("new-event").onclick = () => {
  if (!current) return;
  closeProposal();
  proposalChannel = current;
  dialog("appointment-dialog").showModal();
};
node("browser-zone").textContent = "Time entered in " + Intl.DateTimeFormat().resolvedOptions().timeZone + ".";
node<HTMLFormElement>("propose").onsubmit = event => {
  event.preventDefault();
  const form = node<HTMLFormElement>("propose");
  const input = node<HTMLInputElement>("starts");
  const starts = new Date(input.value);
  const localClock = new Date(starts.valueOf() - starts.getTimezoneOffset() * 60_000);
  if (!Number.isFinite(starts.valueOf()) || localClock.toISOString().slice(0, 16) !== input.value) {
    input.setCustomValidity("Choose a time that exists in your browser time zone.");
    input.reportValidity();
    return;
  }
  const channel = proposalChannel;
  if (!channel || channel !== current || !dialog("appointment-dialog").open) return;
  void submit(form, async valid => {
    await api(chatPath(channel) + "/appointments", {
      title: node<HTMLInputElement>("title").value, starts: starts.toISOString(),
      minutes: node<HTMLInputElement>("minutes").valueAsNumber,
    });
    if (!valid() || channel !== current || channel !== proposalChannel) return;
    closeProposal();
    await refreshAppointments(channel);
  });
};
node<HTMLInputElement>("starts").oninput = event => (event.currentTarget as HTMLInputElement).setCustomValidity("");
for (const control of document.querySelectorAll("dialog")) {
  control.addEventListener("close", () => {
    if (control.open) return;
    if (control.id === "appointment-dialog") closeProposal();
    if (control.id === "profile-dialog") resetForm("edit-profile");
    if (control.id === "details-dialog") node("dialog-details").replaceChildren();
    if (control.id === "people-dialog") {
      ++peopleView;
      node("people").replaceChildren();
    }
  });
}
void boot().catch(report);
