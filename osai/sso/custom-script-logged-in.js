if (!window.osaiRocketRememberLogout) {
  window.osaiRocketRememberLogout = (event) => {
    if (event.type === 'keydown' && !['Enter', ' '].includes(event.key)) return;
    const menuItem = event.target.closest?.('[data-key="logout"], [role^="menuitem"]');
    if (!menuItem) return;
    const isLogout = menuItem.getAttribute('data-key') === 'logout'
      || /^log\s*out$/i.test(menuItem.textContent.trim());
    if (!isLogout) return;
    const pending = window.osaiRocketLogoutReturn;
    if (event.type === 'click' && pending && Date.now() - pending.at < 30000) return;
    window.osaiRocketLogoutReturn = { url: location.href, at: Date.now() };
  };
  document.addEventListener('pointerdown', window.osaiRocketRememberLogout, true);
  document.addEventListener('click', window.osaiRocketRememberLogout, true);
  document.addEventListener('keydown', window.osaiRocketRememberLogout, true);
}
