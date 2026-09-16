(function () {
    "use strict";

    function readJSON(id) {
        var el = document.getElementById(id);
        return el ? JSON.parse(el.textContent) : null;
    }

    var requestData = readJSON("portone-params");
    var messages = readJSON("portone-messages") || {};
    var returnUrl = document.getElementById("portone-return-url").getAttribute("data-url");
    var statusEl = document.getElementById("portone-status");
    var errorEl = document.getElementById("portone-error");

    function showError(message) {
        statusEl.style.display = "none";
        errorEl.textContent = message;
        errorEl.style.display = "block";
    }

    if (typeof PortOne === "undefined") {
        showError(messages.sdkLoadError);
        return;
    }

    statusEl.style.display = "none";

    // PayPal renders its own button into the "portone-ui-container" element instead of opening a payment
    // window automatically. Nothing happens until the customer clicks it.
    //
    // PortOne's own docs show two different call shapes for loadPaymentUI() in different sections
    // (requestData as a positional arg vs. nested inside the options object). Verified empirically in a
    // real browser against the real SDK: requestData must be a separate positional argument -- passing it
    // nested inside the options object makes the SDK report "uiType is required" even though uiType is
    // set, because it never looks inside the nested requestData for it.
    PortOne.loadPaymentUI(requestData, {
        onPaymentSuccess: function () {
            // The success callback only tells us PayPal *reported* success -- never trust that for
            // anything money-related. Sending the browser to ReturnView makes it re-verify the payment
            // against PortOne's API directly, exactly like the redirect-based card/easy-pay flow does.
            window.location.href = returnUrl;
        },
        onPaymentFail: function (error) {
            showError((error && error.message) || messages.paymentError);
        },
    }).catch(function (error) {
        // loadPaymentUI() can also fail before the button ever renders -- e.g. a misconfigured channel
        // key or a network problem while fetching credentials -- which is a separate failure mode from
        // onPaymentFail (that one only fires for a failed payment *attempt* after the button is clicked).
        // Confirmed in a real browser: an invalid channel key rejects this promise with no onPaymentFail
        // call at all. Without this catch, that left the customer looking at a blank page forever, with
        // no button and no explanation.
        showError((error && error.message) || messages.paymentError);
    });
})();
