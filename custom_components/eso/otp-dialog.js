// Extend only ESO's OTP step. The native menu remains available if the
// frontend changes its flow element or this module has yet to load.
customElements.whenDefined("step-flow-form").then(() => {
  const prototype = customElements.get("step-flow-form").prototype;
  const originalUpdated = prototype.updated;
  if (typeof originalUpdated !== "function") return;

  prototype.updated = function (changed) {
    originalUpdated.call(this, changed);
    const root = this.shadowRoot;
    if (!root) return;
    let button = root.querySelector("[data-eso-resend]");
    const step = this.step;
    if (step?.step_id !== "manual_otp" ||
        (step.handler !== "eso" && this.domain !== "eso")) {
      button?.remove();
      return;
    }
    if (button || typeof this.submit !== "function") return;
    const form = root.querySelector("ha-form");
    if (!form) return;

    button = document.createElement("ha-button");
    button.dataset.esoResend = "";
    button.textContent = document.documentElement.lang.toLowerCase().startsWith("lt")
      ? "Siųsti kodą dar kartą"
      : "Resend code";
    button.style.marginTop = "var(--ha-space-4, 16px)";
    button.addEventListener("click", async () => {
      if (this._loading || button.disabled) return;
      button.disabled = true;
      // Reuse HA's authenticated submission, loading state and error handling.
      this._stepData = { code: "eso-resend-code" };
      try {
        await this.submit();
      } finally {
        if (this._stepData?.code === "eso-resend-code") {
          this._stepData = {};
          this.requestUpdate();
        }
        button.disabled = false;
      }
    });
    form.after(button);
  };
});
