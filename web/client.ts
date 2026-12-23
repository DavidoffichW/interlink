type Person = { id: string; name: string; bio: string; online: boolean };
type Me = Person & { timezone: string };
type Channel = { id: string; peer: Person; preview: string | null };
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

async function api<T>(path: string, data?: object, method = "POST"): Promise<T> {
  const response = await fetch(path, data === undefined ? {} : {
    method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(data),
  });
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    throw new RequestError(response.status, body.detail ?? "The request could not be completed.");
  }
  return response.json() as Promise<T>;
}

function errorText(error: unknown) {
  return error instanceof RequestError ? error.message : "Could not reach Interlink. Try again.";
}

let noticeTimer = 0;
function notice(text: string, persistent = false) {
  window.clearTimeout(noticeTimer);
  const region = node("notice");
  region.textContent = text;
  region.hidden = !text;
  if (text && !persistent) noticeTimer = window.setTimeout(() => { region.hidden = true; }, 4500);
}

async function submit(form: HTMLFormElement, work: () => Promise<void>) {
  form.querySelector(".field-error")?.remove();
  const control = form.querySelector<HTMLButtonElement>("button[type=submit]");
  if (control) control.disabled = true;
  try { await work(); }
  catch (error) {
    const feedback = make("p", "field-error", errorText(error));
    feedback.setAttribute("role", "alert");
    if (form.closest("dialog")) form.append(feedback);
    else notice(feedback.textContent ?? "", true);
  } finally {
    if (control) control.disabled = false;
  }
}

const messages = new Map<number, Message>();
let appointments: Appointment[] = [];
let account: Me;
let options: Options;
let channels: Channel[] = [];
let current = "";
let older: number | null = null;
let generation = 0;
let directoryTimer = 0;
let appointmentRevision = 0;
let socket: WebSocket | undefined;
let retry = 350;
let leaving = false;

const dialog = (id: string) => node<HTMLDialogElement>(id);
const activeChannel = () => channels.find((channel) => channel.id === current);
const chatPath = (id: string) => "/api/conversations/" + id;
const time = (value: string, style: Intl.DateTimeFormatOptions) =>
  new Intl.DateTimeFormat(undefined, { ...style, timeZone: account.timezone }).format(new Date(value));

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
    const control = button("", () => { void pick(channel.id).catch(error => notice(errorText(error), true)); });
    control.className = "channel";
    control.dataset.channel = channel.id;
    control.setAttribute("aria-current", String(current === channel.id));
    control.setAttribute("aria-label", peer.name + (peer.online ? ", online" : ", offline"));
    const text = make("span", "channel-text");
    text.append(make("strong", "", peer.name), make("span", "preview", channel.preview ?? "Conversation opened"));
    control.append(avatar(peer), text);
    return control;
  });
  root.replaceChildren(...(items.length ? items : [make("p", "subtle", "Your conversations will appear here.")]));
  if (focused) items.find(item => item.dataset.channel === focused)?.focus();
  const peer = activeChannel()?.peer;
  if (!peer) return;
  const label = make("div");
  label.append(make("strong", "", peer.name), make("span", "subtle", peer.online ? "Online" : "Offline"));
  node("peer").replaceChildren(avatar(peer), label);
}

async function refreshChannels() {
  const result = await api<Channel[]>("/api/conversations");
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
    const mine = message.sender === account.id;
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
  card.append(make("p", "subtle", appointment.minutes + " min · " + account.timezone));
  const actions = make("div", "event-actions");
  const showError = (error: unknown) => {
    card.querySelector(".field-error")?.remove();
    const explanation = make("p", "field-error", errorText(error));
    explanation.setAttribute("role", "alert");
    card.append(explanation);
  };
  const path = "/api/appointments/" + appointment.id;
  if (appointment.status === "proposed" && appointment.proposer !== account.id) {
    const permission = make("label");
    const checkbox = make("input");
    checkbox.type = "checkbox";
    permission.append(checkbox, " Allow the proposer to send me a Google Calendar invitation");
    if (options.calendar) actions.append(permission);
    for (const action of ["accepted", "declined"] as const) {
      const decision = button(action === "accepted" ? "Accept" : "Decline", () => {
        decision.disabled = true;
        void api(path + "/decision", { status: action, invitation_consent: action === "accepted" && checkbox.checked })
          .then(() => { if (current) return refreshAppointments(current); })
          .catch(error => { showError(error); decision.disabled = false; });
      }, action === "accepted");
      actions.append(decision);
    }
  }
  if (appointment.status === "accepted") {
    const download = make("a", "", "Download .ics");
    download.href = path + "/calendar.ics";
    actions.append(download);
    if (options.calendar) {
      const create = (invite: boolean) => {
        void api<{ url: string }>(path + "/google", { invite })
          .then(result => location.assign(result.url)).catch(showError);
      };
      actions.append(button("Add to Google Calendar", () => create(false)));
      if (appointment.invitation_consent && appointment.proposer === account.id) {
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
  sessionStorage.setItem("interlink-conversation", id);
  older = null;
  messages.clear();
  appointments = [];
  node<HTMLFormElement>("compose").reset();
  node("workspace").classList.add("active");
  node("empty").hidden = true;
  node("conversation").hidden = false;
  drawChannels();
  drawMessages(true);
  drawContext();
  await Promise.all([loadHistory(id), refreshAppointments(id)]);
  if (id === current) node("message").focus({ preventScroll: true });
}

function connect() {
  const scheme = location.protocol === "https:" ? "wss:" : "ws:";
  const connection = new WebSocket(scheme + "//" + location.host + "/live");
  socket = connection;
  connection.onmessage = ({ data }) => {
    const event = JSON.parse(data) as Live;
    if (event.type === "ready") {
      if (retry > 350) notice("");
      retry = 350;
      void refreshChannels().catch(() => {});
      if (current) {
        ++generation;
        messages.clear();
        older = null;
        void loadHistory(current).catch(() => {});
        void refreshAppointments(current).catch(() => {});
      }
    } else if (event.type === "message") {
      if (event.message.conversation === current) {
        const scroller = node("scrollback");
        const nearLatest = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 96;
        messages.set(event.message.id, event.message);
        drawMessages(nearLatest);
      }
      queueChannels();
    } else if (event.type === "appointment" && event.channel === current) {
      void refreshAppointments(current).catch(error => notice(errorText(error)));
    } else if (event.type === "conversation") {
      queueChannels();
    } else if (event.type === "presence") {
      for (const channel of channels) if (channel.peer.id === event.user) channel.peer.online = event.online;
      drawChannels();
    }
  };
  connection.onclose = () => {
    if (leaving) return;
    notice("Connection lost. Reconnecting…", true);
    window.setTimeout(async () => {
      if (leaving || socket !== connection) return;
      try { await api<Me>("/api/me"); }
      catch (error) {
        if (error instanceof RequestError && error.status === 401) { location.reload(); return; }
      }
      retry = Math.min(retry * 2, 8000);
      connect();
    }, retry);
  };
}

async function boot() {
  options = await api<Options>("/auth/options");
  try { account = await api<Me>("/api/me"); }
  catch (error) {
    if (!(error instanceof RequestError) || error.status !== 401) throw error;
    const identities = node("identities");
    for (const name of options.local) {
      identities.append(button("Continue as " + name, () => {
        void api("/auth/local", { name }).then(() => location.reload())
          .catch(error => notice(errorText(error), true));
      }));
    }
    if (options.google) {
      identities.append(button("Continue with Google", () => {
        void api<{ url: string }>("/auth/google", {}).then(result => location.assign(result.url))
          .catch(error => notice(errorText(error), true));
      }, true));
    }
    node("signin").hidden = false;
    return;
  }
  node("workspace").hidden = false;
  node("account").hidden = false;
  await refreshChannels();
  const remembered = sessionStorage.getItem("interlink-conversation");
  if (remembered && channels.some(channel => channel.id === remembered)) await pick(remembered);
  connect();
  const result = new URLSearchParams(location.search).get("calendar");
  if (result) {
    history.replaceState(null, "", "/");
    const calendarMessages: Record<string, string> = {
      saved: "Added to Google Calendar.",
      denied: "Calendar access was declined or expired. You can download an .ics file.",
      review: "Check the existing event in Google Calendar.",
      unavailable: "Google Calendar is unavailable. You can download an .ics file.",
    };
    notice(calendarMessages[result] ?? "", result !== "saved");
  }
}

node("new").onclick = () => {
  dialog("people-dialog").showModal();
  const list = node("people");
  list.replaceChildren(make("p", "subtle", "Loading people…"));
  void api<Person[]>("/api/people").then(people => {
    list.replaceChildren(...people.map(person => {
      const choose = button("", () => {
        choose.disabled = true;
        void api<{ id: string }>("/api/conversations", { peer: person.id })
          .then(async ({ id }) => { await refreshChannels(); dialog("people-dialog").close(); await pick(id); })
          .catch(error => { list.append(make("p", "field-error", errorText(error))); choose.disabled = false; });
      });
      choose.className = "channel";
      choose.append(avatar(person), make("strong", "", person.name));
      return choose;
    }));
    if (!people.length) list.append(make("p", "subtle", "No other accounts are available."));
  }).catch(error => list.replaceChildren(make("p", "field-error", errorText(error))));
};
node("back").onclick = () => {
  node("workspace").classList.remove("active");
  document.querySelector<HTMLElement>('.channel[aria-current="true"]')?.focus();
};
node("details").onclick = () => { drawDetails(node("dialog-details")); dialog("details-dialog").showModal(); };
node("logout").onclick = () => {
  void api("/auth/logout", {}).then(() => {
    leaving = true;
    socket?.close();
    sessionStorage.removeItem("interlink-conversation");
    location.reload();
  }).catch(error => notice(errorText(error), true));
};
node("profile").onclick = () => {
  node<HTMLInputElement>("name").value = account.name;
  node<HTMLTextAreaElement>("bio").value = account.bio;
  node<HTMLInputElement>("timezone").value = account.timezone;
  dialog("profile-dialog").showModal();
};
node<HTMLFormElement>("edit-profile").onsubmit = event => {
  event.preventDefault();
  const value = (id: string) => node<HTMLInputElement>(id).value;
  void submit(node("edit-profile"), async () => {
    account = await api<Me>("/api/me", { name: value("name"), bio: value("bio"), timezone: value("timezone") }, "PATCH");
    dialog("profile-dialog").close();
    drawMessages(false);
    drawContext();
  });
};
node("older").onclick = () => { if (older) void loadHistory(current, older).catch(error => notice(errorText(error))); };
node<HTMLFormElement>("compose").onsubmit = event => {
  event.preventDefault();
  const field = node<HTMLTextAreaElement>("message");
  const text = field.value;
  const channel = current;
  void submit(node("compose"), async () => {
    const message = await api<Message>(chatPath(channel) + "/messages", { text });
    if (channel === current) {
      messages.set(message.id, message);
      if (field.value === text) field.value = "";
      drawMessages(true);
      field.focus();
    }
  });
};
node("new-event").onclick = () => { dialog("appointment-dialog").showModal(); };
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
  const channel = current;
  void submit(form, async () => {
    await api(chatPath(channel) + "/appointments", {
      title: node<HTMLInputElement>("title").value, starts: starts.toISOString(),
      minutes: node<HTMLInputElement>("minutes").valueAsNumber,
    });
    form.reset();
    dialog("appointment-dialog").close();
    if (channel === current) await refreshAppointments(channel);
  });
};
node<HTMLInputElement>("starts").oninput = event => (event.currentTarget as HTMLInputElement).setCustomValidity("");
for (const control of document.querySelectorAll("dialog")) {
  control.addEventListener("close", () => control.querySelector(".field-error")?.remove());
}
void boot().catch(error => notice(errorText(error), true));
