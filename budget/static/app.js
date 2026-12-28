// Small progressive enhancements. Every page works without JavaScript.
(function () {
  "use strict";

  // Confirm before destructive submits.
  document.addEventListener("submit", function (e) {
    var msg = e.target.getAttribute("data-confirm");
    if (msg && !window.confirm(msg)) e.preventDefault();
  });

  // Quick add: suggest a category from the place, unless one was tapped already.
  var form = document.getElementById("quick-add");
  if (form) {
    var picked = !!form.querySelector('input[name="category"]:checked');
    form.addEventListener("change", function (e) {
      if (e.target.name === "category") picked = true;
    });
    var place = form.querySelector('input[name="place"]');
    var timer;
    var suggest = function () {
      if (picked || !place.value || place.value.trim().length < 2) return;
      fetch(place.dataset.suggest + "?place=" + encodeURIComponent(place.value), { credentials: "same-origin" })
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(function (data) {
          if (!data || !data.category_id || picked) return;
          var radio = form.querySelector('input[name="category"][value="' + data.category_id + '"]');
          if (radio) {
            radio.checked = true;
            var more = radio.closest("details");
            if (more) more.open = true;
          }
        })
        .catch(function () {});
    };
    if (place) {
      place.addEventListener("input", function () { clearTimeout(timer); timer = setTimeout(suggest, 300); });
      place.addEventListener("change", suggest);
    }
  }

  // Import preview: bulk select buttons.
  document.querySelectorAll("[data-check]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      var mode = btn.getAttribute("data-check");
      document.querySelectorAll('#import-form input[name="include"]:not(:disabled)').forEach(function (cb) {
        cb.checked = mode === "new" ? cb.getAttribute("data-new") === "1" : false;
      });
    });
  });
})();
