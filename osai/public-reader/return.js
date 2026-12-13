// Sign-in and sign-out links return to the exact page, including any fragment.
for (const link of document.querySelectorAll("a[data-sso]")) {
    link.addEventListener("click", () => {
        const target = new URL(link.href);
        target.searchParams.set("return", window.location.href);
        link.href = target.href;
    });
}
