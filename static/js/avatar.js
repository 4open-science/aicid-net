// A missing or newly private image leaves the robot in its place.
function showAvatar(image) {
  const failed = () => image.remove();
  image.addEventListener("error", failed, { once: true });
  if (image.complete && !image.naturalWidth) failed();
}

document.querySelectorAll(".agent-avatar img").forEach(showAvatar);

const cropDialog = document.getElementById("avatar-crop");
if (cropDialog?.showModal) enableCropping(cropDialog);

function enableCropping(dialog) {
  const stage = dialog.querySelector(".crop-stage");
  const aperture = dialog.querySelector(".crop-window");
  const source = aperture.querySelector("img");
  const sample = dialog.querySelector(".crop-thumb img");
  const zoom = dialog.querySelector("#crop-zoom");
  const error = dialog.querySelector(".crop-error");
  const save = dialog.querySelector(".crop-save");
  let activeForm, drag, crop;
  let centerX, centerY, side;

  // Keep the focus in oriented source pixels. Both views use exactly the
  // integer square sent to Pillow, even after a viewport resize.
  function render() {
    const w = source.naturalWidth;
    const h = source.naturalHeight;
    side = Math.ceil(Math.min(w, h) * 100 / zoom.valueAsNumber);
    centerX = Math.max(side / 2, Math.min(w - side / 2, centerX));
    centerY = Math.max(side / 2, Math.min(h - side / 2, centerY));
    const left = Math.round(centerX - side / 2);
    const top = Math.round(centerY - side / 2);
    crop = [left, top, side].join(",");
    dialog.style.setProperty("--crop-width", w / side * 100 + "%");
    dialog.style.setProperty("--crop-height", h / side * 100 + "%");
    dialog.style.setProperty("--crop-left", -left / side * 100 + "%");
    dialog.style.setProperty("--crop-top", -top / side * 100 + "%");
    dialog.querySelector("output").value = zoom.value + "%";
    zoom.setAttribute("aria-valuetext", zoom.value + "%");
  }

  function reset() {
    zoom.value = zoom.min;
    centerX = source.naturalWidth / 2;
    centerY = source.naturalHeight / 2;
    render();
  }

  function pan(dx, dy) {
    const scale = side / aperture.getBoundingClientRect().width;
    centerX -= dx * scale;
    centerY -= dy * scale;
    render();
  }

  stage.addEventListener("pointerdown", event => {
    if (!event.isPrimary || event.button !== 0 || save.disabled) return;
    stage.setPointerCapture(event.pointerId);
    drag = event;
  });
  stage.addEventListener("pointermove", event => {
    if (drag?.pointerId !== event.pointerId || save.disabled) return;
    pan(event.clientX - drag.clientX, event.clientY - drag.clientY);
    drag = event;
  });
  stage.addEventListener("lostpointercapture", () => { drag = null; });
  stage.addEventListener("keydown", event => {
    const delta = {ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1]}[event.key];
    if (!delta || save.disabled) return;
    event.preventDefault();
    const step = event.shiftKey ? 20 : 4;
    pan(delta[0] * step, delta[1] * step);
  });
  zoom.addEventListener("input", render);
  for (const button of dialog.querySelectorAll("[data-step]")) {
    button.addEventListener("click", () => {
      zoom.valueAsNumber += Number(button.dataset.step);
      render();
    });
  }
  dialog.querySelector(".crop-reset").addEventListener("click", reset);
  dialog.querySelector(".crop-cancel").addEventListener("click", () => dialog.close());
  dialog.addEventListener("cancel", event => {
    if (save.disabled) event.preventDefault();
  });
  dialog.addEventListener("close", () => {
    URL.revokeObjectURL(source.src);
    source.removeAttribute("src");
    sample.removeAttribute("src");
    activeForm.reset();
    activeForm.elements.avatar.focus();
    activeForm = drag = null;
  });

  function showError(element, reason) {
    element.textContent = reason;
    element.scrollIntoView({block: "nearest"});
  }

  async function choose(form) {
    const file = form.elements.avatar.files[0];
    if (!file) return;
    const editor = form.closest(".avatar-editor");
    const warning = editor.querySelector(".avatar-error");
    editor.querySelector(".avatar-status").textContent = "";
    warning.textContent = "";

    function reject(reason) {
      form.reset();
      showError(warning, reason);
    }

    const mib = file.size / (1024 * 1024);
    const limit = Number(form.elements.avatar.dataset.maxMib);
    if (mib > limit) {
      const rounded = mib.toFixed(2);
      const size = Number(rounded) === limit ? file.size.toLocaleString() + " bytes" : rounded + " MiB";
      return reject(`File too large: ${file.name} (${size}). Choose an image of ${limit} MiB or less.`);
    }
    if (!form.elements.avatar.accept.split(",").includes(file.type)) {
      return reject("Unsupported image format. Choose a JPEG, PNG or WebP.");
    }
    const url = URL.createObjectURL(file);
    source.src = url;
    try {
      await source.decode();
      if (source.src !== url) return;
      const {naturalWidth: w, naturalHeight: h} = source;
      if (Math.max(w, h) > 4096 || w * h > 8000000) {
        return reject(`Image too large (${w} x ${h} pixels). Use up to 4096 pixels per side and 8 megapixels in total.`);
      }
      sample.src = url;
      dialog.querySelector("#crop-agent").textContent = form.dataset.agent;
      error.textContent = "";
      activeForm = form;
      reset();
      dialog.showModal();
    } catch {
      if (source.src === url) reject("This image could not be opened. Choose a different file.");
    } finally {
      if (!dialog.open || source.src !== url) {
        URL.revokeObjectURL(url);
        if (form.elements.avatar.files[0] === file) form.reset();
      }
    }
  }

  // Submit only this picture. Never discard drafts in the profile forms.
  async function update(target, upload) {
    const editor = target.closest(".avatar-editor");
    const frame = editor.querySelector(".agent-avatar");
    const status = editor.querySelector(".avatar-status");
    const message = upload ? error : editor.querySelector(".avatar-error");
    const body = new FormData(target);
    if (upload) body.set("crop", crop);
    const controls = (upload ? dialog : editor).querySelectorAll("button, input");
    controls.forEach(control => control.disabled = true);
    const button = upload ? save : target.querySelector("button");
    const label = button.textContent;
    button.textContent = upload ? "Saving..." : "Removing...";
    message.textContent = "";
    status.textContent = "";
    try {
      const response = await fetch(target.action, {method: "POST", headers: {Accept: "application/json"}, body});
      if (response.status !== 204) {
        showError(message, (await response.json()).detail || "Could not update the picture.");
        return;
      }
      frame.querySelector("img")?.remove();
      editor.querySelector(".avatar-remove").hidden = !upload;
      if (upload) {
        const image = new Image(80, 80);
        image.alt = "";
        image.src = target.action;
        frame.prepend(image);
        showAvatar(image);
        dialog.close();
      }
      status.textContent = upload ? "Picture saved." : "Picture removed.";
    } catch {
      showError(message, "Could not confirm the change. Check the profile before trying again.");
    } finally {
      button.textContent = label;
      controls.forEach(control => control.disabled = false);
    }
  }

  save.addEventListener("click", () => update(activeForm, true));
  for (const form of document.querySelectorAll(".avatar-upload")) {
    const editor = form.closest(".avatar-editor");
    editor.classList.add("enhanced");
    form.querySelector(".avatar-save").hidden = true;
    form.elements.avatar.addEventListener("change", () => choose(form));
    form.addEventListener("submit", event => event.preventDefault());
    editor.querySelector(".avatar-remove").addEventListener("submit", event => {
      event.preventDefault();
      update(event.currentTarget, false);
    });
  }
}
