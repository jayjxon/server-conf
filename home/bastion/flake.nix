{
  description = "bastion - NixOS host configuration";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
  };

  outputs =
    { self, nixpkgs }:
    {
      nixosConfigurations.bastion = nixpkgs.lib.nixosSystem {
        # hardware-configuration.nix pins nixpkgs.hostPlatform, so eval-config's
        # default (builtins.currentSystem) is not needed - and it is
        # unavailable under pure flake evaluation anyway.
        system = null;
        modules = [ ./configuration.nix ];
      };
    };
}
