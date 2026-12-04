-- Extra autostart processes.
-- o.launch_on_start("my-service")

-- Bromodachi: Japanese quiz buddy daemon, supervised by systemd --user.
-- Each session hands its env to systemd first (HYPRLAND_INSTANCE_SIGNATURE
-- changes every Hyprland restart), then (re)starts the unit. The unit file
-- lives in the repo: ~/lab/bromodachi/systemd/bromodachi.service
o.launch_on_start("sh -c 'systemctl --user import-environment WAYLAND_DISPLAY HYPRLAND_INSTANCE_SIGNATURE XDG_CURRENT_DESKTOP; systemctl --user restart bromodachi.service'")

-- Herdr desktop app. Its core brings kept panes back at login; agents that
-- reported a resume command (~/.local/bin/agent-resume) come back on their
-- conversation instead of as a bare shell.
o.launch_on_start("herdr-app")
