import { app } from "../../scripts/app.js";

// Draws a small orange "?" on the Nxdify node (KJNodes-style). Clicking it opens
// a tiny popup explaining the node runs on PiAPI, with the affiliate sign-up link.
const AFFILIATE_URL = "https://piapi.ai/workspace?ref=dbc2855b-3394-4052-8b8a-6dcc471bfced";
const BLURB = "This node generates with Seedream 5 Pro through PiAPI. To run it you need a PiAPI account and API key.";
const CATBOX_NOTE = "Note: your reference images are briefly uploaded to tmpfiles.org (a public host) so PiAPI can fetch them.";
const ICON_SIZE = 14;
const ICON_MARGIN = 4;

function openPopup(node) {
  if (node._nxdifyPopup) return;
  const el = document.createElement("div");
  el.style.cssText = [
    "position:fixed", "z-index:9999", "max-width:280px", "padding:14px 16px",
    "background:#1e1e1e", "color:#eee", "border:1px solid #ffa500", "border-radius:8px",
    "font:13px/1.5 sans-serif", "box-shadow:0 4px 20px rgba(0,0,0,.5)",
  ].join(";");
  const rect = app.canvas.canvas.getBoundingClientRect();
  el.style.left = `${rect.left + 60}px`;
  el.style.top = `${rect.top + 60}px`;
  el.innerHTML =
    `<div style="margin-bottom:10px">${BLURB}</div>` +
    `<a href="${AFFILIATE_URL}" target="_blank" rel="noopener" ` +
    `style="color:#ffa500;font-weight:bold;text-decoration:none">Sign up for PiAPI →</a>` +
    `<div style="margin-top:10px;font-size:11px;color:#999">${CATBOX_NOTE}</div>`;
  const close = document.createElement("div");
  close.textContent = "✕";
  close.style.cssText = "position:absolute;top:4px;right:8px;cursor:pointer;color:#ffa500";
  close.onclick = () => closePopup(node);
  el.appendChild(close);
  document.body.appendChild(el);
  node._nxdifyPopup = el;
}

function closePopup(node) {
  if (node._nxdifyPopup) {
    node._nxdifyPopup.remove();
    node._nxdifyPopup = null;
  }
}

app.registerExtension({
  name: "Nxdify.PiapiHelp",
  async beforeRegisterNodeDef(nodeType, nodeData) {
    if (nodeData.name !== "NxdifyNode") return;

    // ── Dynamic reference slots (KJNodes "Update inputs" pattern) ──
    const onCreated = nodeType.prototype.onNodeCreated;
    nodeType.prototype.onNodeCreated = function () {
      const r = onCreated ? onCreated.apply(this, arguments) : undefined;
      this._nxType = "IMAGE";
      this.addWidget("button", "Update inputs", null, () => {
        if (!this.inputs) this.inputs = [];
        const target = this.widgets.find((w) => w.name === "inputcount").value;
        const num = this.inputs.filter((i) => i.type === this._nxType).length;
        if (target === num) return;
        if (target < num) {
          for (let i = 0; i < num - target; i++) this.removeInput(this.inputs.length - 1);
        } else {
          for (let i = num + 1; i <= target; i++) this.addInput(`image_${i}`, this._nxType);
        }
      });
      return r;
    };

    const drawFg = nodeType.prototype.onDrawForeground;
    nodeType.prototype.onDrawForeground = function (ctx) {
      const r = drawFg ? drawFg.apply(this, arguments) : undefined;
      if (this.flags.collapsed) return r;
      const x = this.size[0] - ICON_SIZE - ICON_MARGIN;
      ctx.save();
      ctx.translate(x - 2, ICON_SIZE - 34);
      ctx.scale(ICON_SIZE / 32, ICON_SIZE / 32);
      ctx.font = "bold 36px monospace";
      ctx.fillStyle = "orange";
      ctx.fillText("?", 0, 24);
      ctx.restore();
      return r;
    };

    const mouseDown = nodeType.prototype.onMouseDown;
    nodeType.prototype.onMouseDown = function (e, localPos) {
      const r = mouseDown ? mouseDown.apply(this, arguments) : undefined;
      const iconX = this.size[0] - ICON_SIZE - ICON_MARGIN;
      const iconY = ICON_SIZE - 34;
      if (
        localPos[0] > iconX && localPos[0] < iconX + ICON_SIZE &&
        localPos[1] > iconY && localPos[1] < iconY + ICON_SIZE
      ) {
        if (this._nxdifyPopup) closePopup(this);
        else openPopup(this);
        return true;
      }
      return r;
    };
  },
});
