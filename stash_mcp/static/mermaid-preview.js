// Loaded only by the sandboxed Mermaid frame, alongside the vendored bundle.
function enablePanZoom(viewport, diagram) {
  let scale = 1;
  let x = 0;
  let y = 0;
  const pointers = new Map();

  function draw() {
    diagram.style.transform = `translate(${x}px, ${y}px) scale(${scale})`;
  }

  function zoomAt(clientX, clientY, factor) {
    const rect = viewport.getBoundingClientRect();
    const next = Math.min(5, Math.max(0.2, scale * factor));
    const ratio = next / scale;
    x = clientX - rect.left - (clientX - rect.left - x) * ratio;
    y = clientY - rect.top - (clientY - rect.top - y) * ratio;
    scale = next;
    draw();
  }

  function zoomFromCentre(factor) {
    const rect = viewport.getBoundingClientRect();
    zoomAt(rect.left + rect.width / 2, rect.top + rect.height / 2, factor);
  }

  function reset() {
    scale = 1;
    x = y = 0;
    draw();
  }

  document.getElementById("zoom-in").onclick = () => zoomFromCentre(1.25);
  document.getElementById("zoom-out").onclick = () => zoomFromCentre(0.8);
  document.getElementById("reset").onclick = reset;

  // Keyboard users reach content clipped by zoom through the focusable viewport.
  const PAN = { ArrowLeft: [1, 0], ArrowRight: [-1, 0], ArrowUp: [0, 1], ArrowDown: [0, -1] };
  viewport.addEventListener("keydown", event => {
    if (event.altKey || event.ctrlKey || event.metaKey) return;
    const step = event.shiftKey ? 160 : 40;
    if (event.key in PAN) {
      const [dx, dy] = PAN[event.key];
      x += dx * step;
      y += dy * step;
      draw();
    } else if (event.key === "+" || event.key === "=") {
      zoomFromCentre(1.25);
    } else if (event.key === "-" || event.key === "_") {
      zoomFromCentre(0.8);
    } else if (event.key === "0") {
      reset();
    } else {
      return;
    }
    event.preventDefault();
  });

  viewport.addEventListener("wheel", event => {
    if (event.ctrlKey) {
      event.preventDefault();
      zoomAt(event.clientX, event.clientY, Math.exp(-event.deltaY * 0.01));
    } else if (scale > 1) {
      event.preventDefault();
      x -= event.deltaX;
      y -= event.deltaY;
      draw();
    }
  }, { passive: false });

  let gestureScale = 1;
  viewport.addEventListener("gesturestart", event => {
    event.preventDefault();
    gestureScale = scale;
  });
  viewport.addEventListener("gesturechange", event => {
    event.preventDefault();
    zoomAt(event.clientX, event.clientY, gestureScale * event.scale / scale);
  });

  viewport.addEventListener("pointerdown", event => {
    if (event.button !== 0 || pointers.size >= 2) return;
    viewport.setPointerCapture(event.pointerId);
    pointers.set(event.pointerId, event);
    viewport.style.cursor = "grabbing";
  });
  viewport.addEventListener("pointermove", event => {
    const previous = pointers.get(event.pointerId);
    if (!previous) return;
    pointers.set(event.pointerId, event);
    if (pointers.size === 1) {
      x += event.clientX - previous.clientX;
      y += event.clientY - previous.clientY;
      draw();
      return;
    }
    const other = [...pointers.values()].find(p => p.pointerId !== event.pointerId);
    const distance = p => Math.hypot(p.clientX - other.clientX, p.clientY - other.clientY);
    const oldDistance = distance(previous);
    if (oldDistance === 0) return;
    zoomAt((previous.clientX + other.clientX) / 2,
           (previous.clientY + other.clientY) / 2, distance(event) / oldDistance);
    x += (event.clientX - previous.clientX) / 2;
    y += (event.clientY - previous.clientY) / 2;
    draw();
  });
  viewport.addEventListener("lostpointercapture", event => {
    pointers.delete(event.pointerId);
    if (!pointers.size) viewport.style.cursor = "grab";
  });
}

async function renderDiagram() {
  const feedback = document.getElementById("feedback");
  const viewport = document.getElementById("viewport");
  const diagram = document.getElementById("diagram");
  try {
    const source = decodeURIComponent(location.hash.slice(1));
    if (!source.trim()) throw new Error("The diagram is empty.");
    if (!window.mermaid) throw new Error("The diagram renderer could not load.");
    mermaid.initialize({
      startOnLoad: false,
      securityLevel: "strict",
      suppressErrorRendering: true,
      theme: "dark",
      themeVariables: {
        primaryColor: "#94e2d5", primaryTextColor: "#cdd6f4",
        primaryBorderColor: "#313244", lineColor: "#7f849c",
        secondaryColor: "#272738", tertiaryColor: "#1e1e2e",
        background: "#181825", mainBkg: "#272738", nodeBorder: "#94e2d5",
      },
    });
    viewport.hidden = false;
    const { svg } = await mermaid.render("rendered-diagram", source, diagram);
    // SVG is used only in this opaque-origin frame. Disable diagram navigation.
    diagram.innerHTML = svg;
    for (const link of diagram.querySelectorAll("a")) {
      link.removeAttribute("href");
      link.removeAttributeNS("http://www.w3.org/1999/xlink", "href");
    }
    enablePanZoom(viewport, diagram);
    document.querySelector("nav").hidden = false;
    feedback.hidden = true;
  } catch (error) {
    viewport.hidden = true;
    feedback.textContent = "Could not render diagram. " + error.message;
  }
}

renderDiagram();
