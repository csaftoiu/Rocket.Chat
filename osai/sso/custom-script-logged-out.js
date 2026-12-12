if (!window.osaiRocketLoginClick) {
  window.osaiRocketLoginClick = true;
  document.addEventListener('click', (event) => {
    const button = event.target.closest('button');
    if (button?.textContent.trim() !== 'Sign in with OSAI Defense') return;
    event.preventDefault();
    event.stopPropagation();
    location.assign('/oauth/osai?' + new URLSearchParams({ return: location.href }));
  }, true);
}
