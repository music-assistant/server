"""Tests for the folder of a Local files source and the storage location holding it."""

from __future__ import annotations

import pytest
from music_assistant_models.auth import User, UserRole
from music_assistant_models.errors import InsufficientPermissions, InvalidDataError

from music_assistant.constants import CONF_PROVIDERS
from music_assistant.controllers.storage import StorageController, StorageKind
from music_assistant.controllers.storage.models import ShareType
from music_assistant.controllers.webserver.helpers.auth_middleware import set_current_user
from tests.controllers.storage.conftest import FakeProbes, MountTable, mount_line, store_source

SOURCE = "filesystem_local--abc"
MEMBER = User(user_id="member", username="member", role=UserRole.USER)
ROOT_MOUNT = mount_line("/", "ext4")

pytestmark = pytest.mark.usefixtures("probes")


async def test_the_most_specific_location_holds_the_folder(
    storage: StorageController, mount_table: MountTable, probes: FakeProbes
) -> None:
    """The folder comes with the innermost location around it, without a probe."""
    # no fresh probe answers: a probe would show up in the calls
    mount_table.set(
        ROOT_MOUNT, mount_line("/mnt/nas", "cifs"), mount_line("/mnt/nas/music", "ext4")
    )
    store_source(storage, "/mnt/nas/music/Rock/")

    result = await storage.get_source_folder(SOURCE)

    assert result.path == "/mnt/nas/music/Rock"
    assert result.location is not None
    assert (result.location.path, result.location.available) == ("/mnt/nas/music", True)
    assert result.location.used_by == ["My music"]
    assert list(result.to_dict()) == ["path", "location"]
    assert probes.calls == []


async def test_a_folder_outside_every_location(
    storage: StorageController, mount_table: MountTable
) -> None:
    """A folder no storage location holds comes without a location."""
    mount_table.set(ROOT_MOUNT, mount_line("/mnt/nas", "cifs"))
    store_source(storage, "/srv/music")

    result = await storage.get_source_folder(SOURCE)

    assert (result.path, result.location) == ("/srv/music", None)


@pytest.mark.usefixtures("mounter")
@pytest.mark.parametrize(
    "kind", [StorageKind.NETWORK_SHARE, StorageKind.MANUAL], ids=["share", "drive"]
)
async def test_a_location_that_went_away_is_not_available_at_once(
    storage: StorageController, mount_table: MountTable, probes: FakeProbes, kind: StorageKind
) -> None:
    """
    A share or drive unmounted since the list was last built is not available, without a probe.

    :param kind: A network share Music Assistant mounted, or a registered folder on a drive.
    """
    if kind == StorageKind.NETWORK_SHARE:
        location = await storage.add_network_share(ShareType.CIFS, "nas.local", "music")
    else:
        mount_table.mount("/mnt/usb", "ext4")
        location = await storage.add_local_folder("/mnt/usb")
    assert location.available
    store_source(storage, f"{location.path}/Rock")
    mount_table.unmount(location.path)
    probes.calls.clear()

    result = await storage.get_source_folder(SOURCE)

    assert result.location is not None
    assert (result.location.path, result.location.available) == (location.path, False)
    assert probes.calls == []


@pytest.mark.usefixtures("mounter")
async def test_a_member_sees_the_location_without_its_private_details(
    storage: StorageController,
) -> None:
    """A member sees the location of its own source, not who uses it nor how it connects."""
    share = await storage.add_network_share(ShareType.CIFS, "nas.local", "music")
    store_source(storage, f"{share.path}/Rock")
    storage.mass.config.set(
        f"{CONF_PROVIDERS}/{SOURCE}/access", {"owner": MEMBER.user_id, "sharing": "private"}
    )
    set_current_user(MEMBER)

    result = await storage.get_source_folder(SOURCE)

    assert result.path == f"{share.path}/Rock"
    assert result.location is not None
    assert result.location.path == share.path
    assert (result.location.share_name, result.location.server, result.location.share) == (
        None,
        None,
        None,
    )
    assert result.location.used_by == []


async def test_a_member_does_not_see_a_hidden_location(
    storage: StorageController, mount_table: MountTable
) -> None:
    """On a host a member does not see a location Music Assistant did not set up."""
    mount_table.set(ROOT_MOUNT, mount_line("/media/disk", "ext4"))
    store_source(storage, "/media/disk/Music")
    set_current_user(MEMBER)

    result = await storage.get_source_folder(SOURCE)

    assert (result.path, result.location) == ("/media/disk/Music", None)


async def test_a_member_may_not_ask_for_a_source_of_another_user(
    storage: StorageController,
) -> None:
    """The folder of a private source of another user stays hidden from a member."""
    store_source(storage, "/mnt/nas/Rock")
    storage.mass.config.set(
        f"{CONF_PROVIDERS}/{SOURCE}/access", {"owner": "someone_else", "sharing": "private"}
    )
    set_current_user(MEMBER)

    with pytest.raises(InsufficientPermissions):
        await storage.get_source_folder(SOURCE)


@pytest.mark.usefixtures("mounter")
async def test_a_member_sees_the_folder_of_a_shared_source(storage: StorageController) -> None:
    """A source of another user, shared with the member, shows its folder and location."""
    share = await storage.add_network_share(ShareType.CIFS, "nas.local", "music")
    store_source(storage, f"{share.path}/Rock")
    storage.mass.config.set(
        f"{CONF_PROVIDERS}/{SOURCE}/access", {"owner": "someone_else", "sharing": "members"}
    )
    set_current_user(MEMBER)

    result = await storage.get_source_folder(SOURCE)

    assert result.path == f"{share.path}/Rock"
    assert result.location is not None
    assert result.location.path == share.path
    assert (result.location.server, result.location.used_by) == (None, [])


async def test_a_disabled_source_still_has_its_folder(
    storage: StorageController, mount_table: MountTable
) -> None:
    """The folder is read from the stored setup, so a source that is switched off answers too."""
    mount_table.set(ROOT_MOUNT, mount_line("/mnt/nas/music", "cifs"))
    store_source(storage, "/mnt/nas/music/Rock", enabled=False)

    result = await storage.get_source_folder(SOURCE)

    assert result.path == "/mnt/nas/music/Rock"
    assert result.location is not None
    assert result.location.path == "/mnt/nas/music"


@pytest.mark.parametrize(
    ("domain", "has_folder"),
    [(None, False), ("spotify", True), ("filesystem_local", False)],
    ids=["unknown", "other_provider", "no_folder"],
)
async def test_only_a_local_files_source_has_a_folder(
    storage: StorageController, domain: str | None, has_folder: bool
) -> None:
    """
    An instance that is no Local files source reading a folder is refused.

    :param domain: The provider domain of the stored instance, None for no instance.
    :param has_folder: Whether a folder is stored with the instance.
    """
    if domain is not None:
        store_source(storage, "/mnt/nas", domain=domain)
        if not has_folder:
            storage.mass.config.set(f"{CONF_PROVIDERS}/{SOURCE}/setup_data", {})

    with pytest.raises(InvalidDataError) as exc_info:
        await storage.get_source_folder(SOURCE)

    assert exc_info.value.translation_key == "not_a_folder_source"
