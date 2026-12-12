if (!window.osaiRocketRememberLogout) {
  window.osaiRocketRememberLogout = (event) => {
    if (event.type === 'keydown' && !['Enter', ' '].includes(event.key)) return;
    const menuItem = event.target.closest?.('[role="menuitem"]');
    if (!menuItem) return;
    const isLogout = menuItem.getAttribute('data-key') === 'logout'
      || /^log\s*out$/i.test(menuItem.textContent.trim());
    if (isLogout) window.osaiRocketLogoutReturn = { url: location.href, at: Date.now() };
  };
  document.addEventListener('pointerdown', window.osaiRocketRememberLogout, true);
  document.addEventListener('click', window.osaiRocketRememberLogout, true);
  document.addEventListener('keydown', window.osaiRocketRememberLogout, true);
}
