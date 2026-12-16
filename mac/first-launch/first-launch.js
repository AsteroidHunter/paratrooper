// The first-launch page's behaviour: ask the shell to check the typed address, and on success
// ask it to open that address. The page never decides what is a valid address; the shell does
// (address.rs) and answers with the sentence to show. Plain script, no packages, because this
// page is bundled into the app and loaded under a strict content security policy.
(function () {
  "use strict";
  var form = document.getElementById("form");
  var field = document.getElementById("address");
  var button = document.getElementById("connect");
  var refusal = document.getElementById("refusal");

  // Change Address... opens this page with the address the app is on now.
  var current = new URLSearchParams(window.location.search).get("current");
  if (current) {
    field.value = current;
  }

  function invoke(name, args) {
    return window.__TAURI__.core.invoke(name, args);
  }

  function say(text) {
    refusal.textContent = text;
  }

  function busy(on) {
    button.disabled = on;
    field.disabled = on;
    if (!on) {
      field.focus();
    }
  }

  form.addEventListener("submit", function (event) {
    event.preventDefault();
    if (button.disabled) {
      return;
    }
    say("");
    busy(true);
    invoke("check_address", { address: field.value })
      .then(function (origin) {
        return invoke("open_address", { origin: origin });
      })
      .catch(function (why) {
        say(typeof why === "string" ? why : "Something went wrong. Try again.");
        busy(false);
      });
    // On success the shell replaces this window's page, so the form stays disabled until then.
  });
})();
