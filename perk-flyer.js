document.addEventListener("click", async event => {
  const button = event.target.closest("[data-perk-flyer]");
  if (!button) return;

  const status = button.parentElement.querySelector("[role=status]");
  button.disabled = true;
  status.textContent = "";
  try {
    const art = new Image();
    art.src = button.dataset.perkFlyer;
    await art.decode();
    const canvas = document.createElement("canvas");
    canvas.width = art.naturalWidth * 2;
    canvas.height = art.naturalHeight * 2;
    canvas.getContext("2d").drawImage(art, 0, 0, canvas.width, canvas.height);
    const png = await new Promise(resolve => canvas.toBlob(resolve, "image/png"));
    if (!png) throw new Error("PNG export unavailable");

    const url = URL.createObjectURL(png);
    const link = document.createElement("a");
    link.href = url;
    link.download = button.dataset.filename;
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 30000);
    status.textContent = "Flyer downloaded.";
  } catch {
    status.textContent = "Could not export the PNG. Try again or download the print flyer.";
  } finally {
    button.disabled = false;
  }
});
