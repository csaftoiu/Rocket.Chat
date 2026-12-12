const requestedLogout = window.osaiRocketLogoutReturn;
delete window.osaiRocketLogoutReturn;
if (requestedLogout && Date.now() - requestedLogout.at < 30000) {
  location.assign('/auth/osai/signout?' + new URLSearchParams({ return: requestedLogout.url }));
}
