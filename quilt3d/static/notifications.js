(() => {
  const panel = document.querySelector(".notification-push");
  if (!panel) return;

  const status = document.getElementById("notification-status");
  const pushButton = document.getElementById("notification-push");
  const testButton = document.getElementById("notification-test");
  let localSubscription = null;

  const updateForm = () => {
    const scope = document.getElementById("notification-scope");
    const channel = document.getElementById("notification-channel");
    const printer = document.getElementById("notification-printer-field");
    const webhook = document.getElementById("notification-webhook-field");
    printer.hidden = scope.value !== "printer";
    webhook.hidden = channel.value !== "webhook";
    printer.querySelector("select").required = scope.value === "printer";
    webhook.querySelector("input").required = channel.value === "webhook";
    document.getElementById("notification-event-help").hidden = scope.value !== "mine";
    document.querySelectorAll('.notification-events input[value="attention"], .notification-events input[value="offline"]')
      .forEach((input) => {
        input.disabled = scope.value === "mine";
        if (input.disabled) input.checked = false;
      });
  };
  document.getElementById("notification-scope").addEventListener("change", updateForm);
  document.getElementById("notification-channel").addEventListener("change", updateForm);
  updateForm();

  const supported = panel.dataset.enabled === "1"
    && window.isSecureContext
    && "serviceWorker" in navigator
    && "PushManager" in window
    && "Notification" in window;
  if (!supported) {
    if (panel.dataset.enabled === "1") {
      status.textContent = "Browser push requires a supported browser and HTTPS (localhost is supported).";
    }
    pushButton.disabled = true;
    return;
  }

  const setStatus = (message) => { status.textContent = message; };
  const post = async (url, body) => {
    const response = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.detail || "Request failed");
    return result;
  };
  const registration = navigator.serviceWorker.register("/service-worker.js");

  const refresh = async () => {
    const currentRegistration = await registration;
    localSubscription = await currentRegistration.pushManager.getSubscription();
    pushButton.textContent = localSubscription ? "Disable this browser" : "Enable this browser";
    testButton.disabled = Number(panel.dataset.subscriptions) === 0;
  };
  refresh().catch((error) => setStatus(error.message));

  pushButton.addEventListener("click", async () => {
    pushButton.disabled = true;
    try {
      if (localSubscription) {
        await post("/api/notifications/push/remove", { endpoint: localSubscription.endpoint });
        await localSubscription.unsubscribe();
        localSubscription = null;
        panel.dataset.subscriptions = String(Math.max(0, Number(panel.dataset.subscriptions) - 1));
        setStatus("Browser push is disabled on this browser.");
      } else {
        const permission = await Notification.requestPermission();
        if (permission !== "granted") throw new Error("Allow notifications in your browser to enable push.");
        const currentRegistration = await registration;
        const existing = await currentRegistration.pushManager.getSubscription();
        const key = panel.dataset.publicKey;
        const padding = "=".repeat((4 - key.length % 4) % 4);
        const bytes = atob((key + padding).replace(/-/g, "+").replace(/_/g, "/"));
        const applicationServerKey = Uint8Array.from(bytes, (char) => char.charCodeAt(0));
        const subscription = existing || await currentRegistration.pushManager.subscribe({
            userVisibleOnly: true,
            applicationServerKey,
          });
        await post("/api/notifications/push", subscription.toJSON());
        localSubscription = subscription;
        panel.dataset.subscriptions = String(Number(panel.dataset.subscriptions) + 1);
        setStatus("Browser push is enabled on this browser.");
      }
      await refresh();
    } catch (error) {
      setStatus(error.message);
    } finally {
      pushButton.disabled = false;
    }
  });

  testButton.addEventListener("click", async () => {
    testButton.disabled = true;
    try {
      const result = await post("/api/notifications/push/test", {});
      setStatus(result.sent ? "Test notification sent." : "No browser push subscription could be reached.");
    } catch (error) {
      setStatus(error.message);
    } finally {
      testButton.disabled = false;
    }
  });
})();
