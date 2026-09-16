(function () {
    "use strict";

    function readJSON(id) {
        var el = document.getElementById(id);
        return el ? JSON.parse(el.textContent) : null;
    }

    var params = readJSON("portone-params");
    var messages = readJSON("portone-messages") || {};
    var errorEl = document.getElementById("portone-error");
    var payEl = document.getElementById("portone-pay");

    function showError(message) {
        errorEl.textContent = message;
        errorEl.style.display = "block";
    }

    function start() {
        errorEl.style.display = "none";
        if (typeof PortOne === "undefined") {
            showError(messages.sdkLoadError);
            return;
        }
        // Some payment methods (e.g. Naver Pay) open their own popup window on PC as part of the payment
        // window PortOne renders. Browsers only allow a popup opened synchronously inside a real user
        // click -- triggering this automatically on page load instead gets it silently blocked as a
        // third-party popup, with no error and no visible window at all. So this must only ever run from
        // the "Pay now" button's click handler, never automatically; that's also why there's no separate
        // "retry" button -- clicking "Pay now" again after a failure is itself a fresh user gesture.
        //
        // With forceRedirect: true, a successful call navigates the browser away and never resolves here.
        // This promise only rejects on errors that happen before the payment window even opens (e.g. a
        // configuration problem).
        PortOne.requestPayment(params).then(function (response) {
            if (response && response.code) {
                showError(response.message || messages.paymentError);
            }
        }).catch(function () {
            showError(messages.paymentError);
        });
    }

    payEl.addEventListener("click", start);
})();
