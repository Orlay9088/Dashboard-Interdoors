(function () {
    const selector = ".notification-bell";

    document.addEventListener("toggle", function (event) {
        const opened = event.target;
        if (!opened.matches || !opened.matches(selector) || !opened.open) return;
        document.querySelectorAll(selector).forEach(function (item) {
            if (item !== opened) item.open = false;
        });
    }, true);

    document.addEventListener("click", function (event) {
        if (event.target.closest(selector)) return;
        document.querySelectorAll(selector + "[open]").forEach(function (item) {
            item.open = false;
        });
    });

    document.addEventListener("keydown", function (event) {
        if (event.key !== "Escape") return;
        const opened = document.querySelector(selector + "[open]");
        if (!opened) return;
        opened.open = false;
        opened.querySelector("summary")?.focus();
    });
})();
