// <form data-autosubmit>: changing any <select> inside submits the form, so the page needs no Apply button.
// Pair it with a <noscript> submit button so the form still works without JavaScript.

document.addEventListener("change", (e) => {
  const select = e.target;
  if (!(select instanceof HTMLSelectElement)) return;
  const form = select.closest("form[data-autosubmit]");
  if (form) form.requestSubmit();
});
