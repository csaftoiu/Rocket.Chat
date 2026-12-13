const fs = require("node:fs");
const member = process.env.MONGO_MEMBER;
const password = (name) => fs.readFileSync(`/run/operator/${name}.password`, "utf8").trim();

try {
  const admin = db.getSiblingDB("admin");
  const operatorPassword = password("operator");

  // A fresh instance accepts replica initialization and the first admin only
  // from its own loopback namespace via the MongoDB localhost exception.
  try {
    admin.auth("osaid_operator", operatorPassword);
  } catch (error) {
    if (error.code !== 18) throw error;

    try {
      admin.runCommand({
        replSetInitiate: { _id: "osaid", members: [{ _id: 0, host: member }] },
      });
    } catch (initError) {
      if (initError.code !== 23) throw initError;
    }

    for (let attempt = 0; attempt < 30; attempt++) {
      if (admin.runCommand({ hello: 1 }).isWritablePrimary) break;
      sleep(1000);
    }
    admin.createUser({ user: "osaid_operator", pwd: operatorPassword, roles: ["root"] });
    admin.auth("osaid_operator", operatorPassword);
  }

  const topology = admin.runCommand({ hello: 1 });
  assert.equal(topology.setName, "osaid");
  assert.deepEqual(topology.hosts, [member]);

  const rocket = db.getSiblingDB("rocketchat");
  const adapter = db.getSiblingDB("osaid_sso");
  const readerRole = "osaid_public_reader";
  const readerPrivileges = [
    "rocketchat_room",
    "rocketchat_message",
    "rocketchat_uploads",
    "rocketchat_settings",
    "rocketchat_team",
  ].map((collection) => ({
    resource: { db: rocket.getName(), collection }, actions: ["find"],
  }));

  if (!rocket.getRole(readerRole)) {
    rocket.createRole({ role: readerRole, privileges: readerPrivileges, roles: [] });
  } else {
    const current = rocket.getRole(readerRole, { showPrivileges: true });
    const serialize = (items) => items.map(({ resource: { db, collection }, actions }) =>
      JSON.stringify([db, collection, [...actions].sort()])).sort();
    assert.deepEqual(serialize(current.privileges), serialize(readerPrivileges));
    assert.deepEqual(current.roles, []);
  }

  for (const [database, name, roles] of [
    [rocket, "rocket", ["readWrite"]],
    [adapter, "adapter", ["readWrite"]],
    [rocket, "reader", [readerRole]],
    [admin, "backup", ["backup"]],
  ]) {
    const user = `osaid_${name}`;
    const current = database.getUser(user);
    if (!current) {
      database.createUser({ user, pwd: password(name), roles, mechanisms: ["SCRAM-SHA-256"] });
    } else {
      assert.deepEqual(current.roles, roles.map((role) => ({ role, db: database.getName() })));
      assert.deepEqual(current.mechanisms, ["SCRAM-SHA-256"]);
    }
  }

  print("MongoDB replica and scoped users verified");
} catch (error) {
  console.error(`MongoDB bootstrap failed (${error.codeName || error.name})`);
  quit(1);
}
