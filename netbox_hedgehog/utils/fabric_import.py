"""
Fabric profile import utilities (DIET-144).

Provides parsing and import capabilities for Hedgehog Fabric switch profiles.
"""

import re
import requests
from typing import Dict, List, Any, Optional
from django.core.exceptions import ValidationError
from django.db import transaction

from dcim.models import DeviceType, Manufacturer, InterfaceTemplate
from netbox_hedgehog.models.topology_planning import (
    DeviceTypeExtension,
    BreakoutOption,
)


# Value of wiringapi.NonBreakoutPortExceptionSuffix in the pinned fabric source.
# This is the only Go constant expression the parser resolves; nothing is evaluated.
# The identifier must end at a boundary so longer names are not truncated to a match.
_NON_BREAKOUT_SUFFIX_EXPR = r'\s*\+\s*wiringapi\.NonBreakoutPortExceptionSuffix(?![\w.])'
NON_BREAKOUT_PORT_EXCEPTION_SUFFIX = "-nb"


class FabricProfileGoParser:
    """
    Parser for Hedgehog Fabric switch profiles defined in Go source files.

    This is a temporary regex-based parser that will be replaced when fabric
    provides a JSON snapshot exporter (see follow-up issue).

    Actual Go structure (pkg/ctrl/switchprofile/):
    var DeviceName = wiringapi.SwitchProfile{
        ObjectMeta: kmetav1.ObjectMeta{Name: "device-name"},
        Spec: wiringapi.SwitchProfileSpec{
            DisplayName: "Manufacturer ModelName",
            Features: wiringapi.SwitchProfileFeatures{MCLAG: true/false, ...},
            Ports: map[string]wiringapi.SwitchProfilePort{
                "E1/1": {NOSName: "1/1", Label: "1", Profile: "OSFP-800G", ...},
                ...
            },
            PortProfiles: map[string]wiringapi.SwitchProfilePortProfile{
                "OSFP-800G": {
                    Breakout: &wiringapi.SwitchProfilePortProfileBreakout{
                        Default: "1x800G",
                        Supported: map[string]...{"1x800G": {...}, ...},
                    },
                },
                ...
            },
        },
    }
    """

    def __init__(self):
        """Initialize the parser."""
        pass

    def parse_profile_from_file(self, file_path: str) -> Dict[str, Any]:
        """
        Parse a fabric profile from a local Go source file.

        Args:
            file_path: Path to the .go profile file

        Returns:
            Dictionary with parsed profile data (same format as parse_profile_from_url)

        Raises:
            FileNotFoundError: If file doesn't exist
            ValidationError: If parsing fails or required fields missing
        """
        with open(file_path, 'r', encoding='utf-8') as f:
            go_source = f.read()

        return self._parse_go_source(go_source)

    def parse_profile_from_url(self, url: str) -> Dict[str, Any]:
        """
        Fetch and parse a fabric profile from a GitHub URL.

        Args:
            url: GitHub raw content URL for the .go profile file

        Returns:
            Dictionary with parsed profile data:
            {
                "object_meta": {"name": "device-model"},
                "spec": {
                    "display_name": "Manufacturer ModelName",
                    "ports": {"E1/1": {...}, "E1/2": {...}, ...},
                    "port_profiles": {
                        "OSFP-800G": {
                            "breakout": {
                                "default": "1x800G",
                                "supported": {"1x800g": {...}, ...}
                            }
                        },
                        ...
                    },
                    "features": {"MCLAG": True/False, ...}
                }
            }

        Raises:
            requests.HTTPError: If URL fetch fails
            ValidationError: If parsing fails or required fields missing
        """
        # Fetch the Go source file
        response = requests.get(url, timeout=30)
        response.raise_for_status()

        go_source = response.text

        # Parse the Go source
        return self._parse_go_source(go_source)

    def _parse_go_source(self, go_source: str) -> Dict[str, Any]:
        """
        Parse Go source code to extract profile data.

        Args:
            go_source: Raw Go source code content

        Returns:
            Parsed profile dictionary

        Raises:
            ValidationError: If parsing fails or required fields missing
        """
        result = {
            "object_meta": {},
            "spec": {
                "ports": {},
                "port_profiles": {},
                "features": {}
            }
        }

        # Extract ObjectMeta.Name
        # Pattern: ObjectMeta: kmetav1.ObjectMeta{Name: "device-name"}
        # OR: ObjectMeta: kmetav1.ObjectMeta{Name: meta.SwitchProfileVS}
        name_match = re.search(
            r'ObjectMeta:\s*kmetav1\.ObjectMeta\s*\{\s*Name:\s*"([^"]+)"',
            go_source
        )
        if name_match:
            result["object_meta"]["name"] = name_match.group(1)
        else:
            # Try matching constant reference pattern (e.g., meta.SwitchProfileVS)
            const_name_match = re.search(
                r'ObjectMeta:\s*kmetav1\.ObjectMeta\s*\{\s*Name:\s*meta\.(\w+)',
                go_source
            )
            if const_name_match:
                # Convert constant name to lowercase with hyphens (e.g., SwitchProfileVS -> vs)
                const_name = const_name_match.group(1)
                # For VS, just use "vs"
                if const_name == "SwitchProfileVS" or const_name.endswith("VS"):
                    result["object_meta"]["name"] = "vs"
                else:
                    # Fallback: convert CamelCase to kebab-case
                    result["object_meta"]["name"] = const_name.lower()
            else:
                raise ValidationError("Could not extract ObjectMeta.Name from profile")

        # Extract Spec.DisplayName
        display_name_match = re.search(r'DisplayName:\s*"([^"]+)"', go_source)
        if display_name_match:
            result["spec"]["display_name"] = display_name_match.group(1)
        else:
            raise ValidationError("Could not extract Spec.DisplayName from profile")

        # Extract Ports
        result["spec"]["ports"] = self._parse_ports(go_source)

        # Extract PortProfiles
        result["spec"]["port_profiles"] = self._parse_port_profiles(go_source)

        for name, port in result["spec"]["ports"].items():
            if "group" in port:
                profile = result["spec"]["port_profiles"].get(port["profile"], {})
                if "breakout" in profile or not profile.get("speed", {}).get("supported"):
                    raise ValidationError(
                        f"Invalid speed profile {port['profile']} for group {port['group']} on {name}"
                    )

        # Extract Features (MCLAG, etc.)
        result["spec"]["features"] = self._parse_features(go_source)

        # Validate required fields
        self._validate_parsed_data(result)

        return result

    @staticmethod
    def _parse_port_groups(source: str) -> Dict[str, str]:
        """Read the flat PortGroups literal only. Other maps may reuse its keys."""
        start = re.search(r'\bPortGroups:\s*map\[string\]wiringapi\.SwitchProfilePortGroup\s*\{', source)
        if not start:
            return {}
        groups = {}
        offset = start.end()
        entry = re.compile(r'\s*"([^"\\]+)"\s*:\s*\{([^{}]*)\}\s*(?:,|(?=\}))')
        while not re.match(r'\s*\}', source[offset:]):
            match = entry.match(source, offset)
            if not match:
                raise ValidationError("Unsupported PortGroups entry")
            key, fields = match.groups()
            profiles = re.findall(r'(?:^|,)\s*Profile:\s*"([^"\\]+)"(?=\s*(?:,|$))', fields)
            if key in groups or len(profiles) != 1 or len(re.findall(r'\bProfile:', fields)) != 1:
                raise ValidationError(f"Invalid or duplicate switch port group {key}")
            groups[key] = profiles[0]
            offset = match.end()
        return groups

    def _parse_ports(self, go_source: str) -> Dict[str, Dict[str, Any]]:
        """
        Extract port definitions from Go source.

        Args:
            go_source: Raw Go source code

        Returns:
            Dictionary of port name to port data: {"E1/1": {...}, "E1/2": {...}, ...}
        """
        ports = {}
        # Ignore commented declarations while retaining quoted strings containing //.
        go_source = re.sub(
            r'("(?:[^"\\]|\\.)*")|//[^\n]*|/\*.*?\*/',
            lambda match: match.group(1) or ' ', go_source, flags=re.DOTALL,
        )
        groups = self._parse_port_groups(go_source)

        # Simpler approach: just find all "E1/N": {...} patterns in the entire file
        # Since we only want E1/ ports, this avoids complex block extraction
        # Pattern: "E1/N": {NOSName: "...", Label: "...", Profile: "...", ...}
        port_pattern = re.compile(
            r'"(E1/\d+)":\s*\{([^}]+)\}',
            re.MULTILINE
        )

        for match in port_pattern.finditer(go_source):
            port_key = match.group(1)
            port_content = match.group(2)

            # Extract port fields
            port_data = {}

            # Extract NOSName
            nos_name_match = re.search(r'NOSName:\s*"([^"]+)"', port_content)
            if nos_name_match:
                port_data["nos_name"] = nos_name_match.group(1)

            # Extract Label
            label_match = re.search(r'Label:\s*"([^"]+)"', port_content)
            if label_match:
                port_data["label"] = label_match.group(1)

            # Extract Profile
            # Only a COMPLETE plain quoted literal, or that literal plus exactly the known
            # suffix constant, is recognised. Any other expression (unknown constant,
            # longer identifier, extra concatenation) leaves the port profile unresolved.
            profile_match = re.search(
                r'(?<!\w)Profile:\s*"([^"]+)"(' + _NON_BREAKOUT_SUFFIX_EXPR + r')?'
                r'(?=\s*(?:,|\Z))',
                port_content
            )
            if profile_match:
                port_data["profile"] = profile_match.group(1) + (
                    NON_BREAKOUT_PORT_EXCEPTION_SUFFIX if profile_match.group(2) else ""
                )

            # A grouped port inherits its speed profile and retains the group key
            # for Switch.spec.portGroupSpeeds. Do not guess from its label or NOS name.
            if re.search(r'\bGroup:', port_content):
                keys = re.findall(r'(?:^|,)\s*Group:\s*"([^"\\]+)"(?=\s*(?:,|$))', port_content)
                if (len(keys) != 1 or keys[0] not in groups or re.search(r'\bProfile:', port_content)
                        or len(re.findall(r'\bGroup:', port_content)) != 1):
                    raise ValidationError(f"Invalid or unresolved group for switch port {port_key}")
                port_data["group"] = keys[0]
                port_data["profile"] = groups[keys[0]]

            ports[port_key] = port_data

        if not ports:
            raise ValidationError("No E1/N ports found in profile")

        return ports

    def _parse_port_profiles(self, go_source: str) -> Dict[str, Dict[str, Any]]:
        """
        Extract port profile definitions from Go source.

        Args:
            go_source: Raw Go source code

        Returns:
            Dictionary of profile name to profile data:
            {
                "OSFP-800G": {
                    "breakout": {
                        "default": "1x800G",
                        "supported": {"1x800g": {...}, "2x400g": {...}, ...}
                    }
                },
                "SFP28-25G": {
                    "speed": {
                        "default": "25G",
                        "supported": ["1G", "10G", "25G"]
                    }
                },
                ...
            }
        """
        port_profiles = {}

        # Find the PortProfiles map block
        # Pattern: PortProfiles: map[string]wiringapi.SwitchProfilePortProfile{...}
        profiles_block_match = re.search(
            r'PortProfiles:\s*map\[string\]wiringapi\.SwitchProfilePortProfile\s*\{(.+?)\n\s*\},?\s*\n\s*Pipelines',
            go_source,
            re.DOTALL
        )

        if not profiles_block_match:
            # Try alternative ending pattern
            profiles_block_match = re.search(
                r'PortProfiles:\s*map\[string\]wiringapi\.SwitchProfilePortProfile\s*\{(.+)$',
                go_source,
                re.DOTALL
            )

        if not profiles_block_match:
            # PortProfiles might be optional
            return port_profiles

        profiles_block = profiles_block_match.group(1)

        # Extract individual port profile entries
        # Pattern: "ProfileName": {...} where ProfileName contains hyphens (OSFP-800G, SFP28-25G)
        # This avoids matching breakout modes like "1x800G" which don't have hyphens

        # Find profile names - look for quoted strings with hyphens followed by :\s*{
        # This distinguishes profile names (SFP28-25G, OSFP-800G) from breakout modes (1x800G)
        # A key may carry the known "+ wiringapi.NonBreakoutPortExceptionSuffix" expression.
        profile_name_pattern = re.compile(
            r'("([^"]*-[^"]*)"(' + _NON_BREAKOUT_SUFFIX_EXPR + r')?):\s*\{'
        )
        profile_keys = [
            (m.group(1),
             m.group(2) + (NON_BREAKOUT_PORT_EXCEPTION_SUFFIX if m.group(3) else ""))
            for m in profile_name_pattern.finditer(profiles_block)
        ]

        for key_source, profile_name in profile_keys:
            # Extract the profile block for this name
            # This is tricky because the block might contain nested {...}
            # Use a more sophisticated approach

            # Find the start of this profile
            profile_start = profiles_block.find(key_source + ':')
            if profile_start == -1:
                continue

            # Find the matching closing brace
            # Count braces to find the matching close
            brace_count = 0
            start_brace = profiles_block.find('{', profile_start)
            if start_brace == -1:
                continue

            profile_end = start_brace
            for i in range(start_brace, len(profiles_block)):
                if profiles_block[i] == '{':
                    brace_count += 1
                elif profiles_block[i] == '}':
                    brace_count -= 1
                    if brace_count == 0:
                        profile_end = i
                        break

            profile_content = profiles_block[start_brace:profile_end+1]

            # Parse the profile content
            profile_data = {}

            # Check if it has Breakout
            if 'Breakout:' in profile_content:
                breakout_data = self._parse_breakout(profile_content)
                if breakout_data:
                    profile_data["breakout"] = breakout_data

            # Check if it has Speed
            if 'Speed:' in profile_content:
                speed_data = self._parse_speed(profile_content)
                if speed_data:
                    profile_data["speed"] = speed_data

            if profile_data:
                port_profiles[profile_name] = profile_data

        return port_profiles

    def _parse_breakout(self, profile_content: str) -> Optional[Dict[str, Any]]:
        """
        Parse breakout configuration from a port profile.

        Args:
            profile_content: Content of a PortProfile block

        Returns:
            Breakout data:
            {
                "default": "1x800G",
                "supported": {"1x800g": {...}, "2x400g": {...}, ...}
            }
        """
        breakout_data = {}

        # Extract Default
        default_match = re.search(r'Default:\s*"([^"]+)"', profile_content)
        if default_match:
            breakout_data["default"] = default_match.group(1)

        # Extract Supported map using brace counting (more reliable than regex)
        # Pattern: Supported: map[string]wiringapi.SwitchProfilePortProfileBreakoutMode{...}
        supported_start = profile_content.find('Supported:')
        if supported_start != -1:
            # Find the opening brace for the Supported map
            map_start = profile_content.find('{', supported_start)
            if map_start != -1:
                # Count braces to find matching close
                brace_count = 0
                map_end = map_start
                for i in range(map_start, len(profile_content)):
                    if profile_content[i] == '{':
                        brace_count += 1
                    elif profile_content[i] == '}':
                        brace_count -= 1
                        if brace_count == 0:
                            map_end = i
                            break

                supported_block = profile_content[map_start+1:map_end]
                supported_modes = {}

                # Extract mode entries
                # Pattern: "ModeID": {Offsets: []string{"0", "4"}}
                mode_pattern = re.compile(r'"([^"]+)":\s*\{([^}]+)\}')

                for mode_match in mode_pattern.finditer(supported_block):
                    mode_id = mode_match.group(1).lower()  # Normalize to lowercase
                    mode_content = mode_match.group(2)

                    # Extract Offsets
                    offsets_match = re.search(r'Offsets:\s*\[\]string\{([^}]*)\}', mode_content)
                    offsets = []
                    if offsets_match:
                        offsets_str = offsets_match.group(1)
                        # Extract quoted strings
                        offsets = re.findall(r'"([^"]+)"', offsets_str)

                    supported_modes[mode_id] = {"offsets": offsets}

                if supported_modes:
                    breakout_data["supported"] = supported_modes

        return breakout_data if breakout_data else None

    def _parse_speed(self, profile_content: str) -> Optional[Dict[str, Any]]:
        """
        Parse speed configuration from a port profile.

        Args:
            profile_content: Content of a PortProfile block

        Returns:
            Speed data:
            {
                "default": "25G",
                "supported": ["1G", "10G", "25G"]
            }
        """
        speed_data = {}

        # Extract Default
        default_match = re.search(r'Default:\s*"([^"]+)"', profile_content)
        if default_match:
            speed_data["default"] = default_match.group(1)

        # Extract Supported list
        # Pattern: Supported: []string{"1G", "10G", "25G"}
        supported_match = re.search(r'Supported:\s*\[\]string\s*\{([^}]+)\}', profile_content)
        if supported_match:
            supported_str = supported_match.group(1)
            # Extract quoted strings
            supported_list = re.findall(r'"([^"]+)"', supported_str)
            speed_data["supported"] = supported_list

        return speed_data if speed_data else None

    def _parse_features(self, go_source: str) -> Dict[str, bool]:
        """
        Extract feature flags from Go source.

        Args:
            go_source: Raw Go source code

        Returns:
            Dictionary of features: {"MCLAG": True/False, ...}
        """
        features = {}

        # Find Features block
        # Pattern: Features: wiringapi.SwitchProfileFeatures{MCLAG: true, ...}
        features_match = re.search(
            r'Features:\s*wiringapi\.SwitchProfileFeatures\s*\{([^}]+)\}',
            go_source
        )

        if features_match:
            features_block = features_match.group(1)

            # Extract MCLAG
            mclag_match = re.search(r'MCLAG:\s*(true|false)', features_block)
            if mclag_match:
                features["MCLAG"] = mclag_match.group(1) == "true"

            # Extract other features if needed
            # ESLAG, ACLs, L2VNI, L3VNI, RoCE, etc.
            # For now, just MCLAG is required

        # Default MCLAG to False if not found
        if "MCLAG" not in features:
            features["MCLAG"] = False

        return features

    def _validate_parsed_data(self, data: Dict[str, Any]) -> None:
        """
        Validate that all required fields are present in parsed data.

        Args:
            data: Parsed profile dictionary

        Raises:
            ValidationError: If required fields are missing
        """
        # Required top-level keys
        if "object_meta" not in data:
            raise ValidationError("Missing object_meta in parsed data")
        if "spec" not in data:
            raise ValidationError("Missing spec in parsed data")

        # Required ObjectMeta fields
        if "name" not in data["object_meta"]:
            raise ValidationError("Missing object_meta.name in parsed data")

        # Required Spec fields
        if "display_name" not in data["spec"]:
            raise ValidationError("Missing spec.display_name in parsed data")
        if "ports" not in data["spec"]:
            raise ValidationError("Missing spec.ports in parsed data")
        if "port_profiles" not in data["spec"]:
            raise ValidationError("Missing spec.port_profiles in parsed data")
        if "features" not in data["spec"]:
            raise ValidationError("Missing spec.features in parsed data")

        # Validate ports is not empty
        if not data["spec"]["ports"]:
            raise ValidationError("spec.ports is empty - no ports found")


class FabricProfileImporter:
    """
    Import service for Hedgehog Fabric switch profiles into NetBox.

    Creates/updates DeviceType, DeviceTypeExtension, InterfaceTemplate, and BreakoutOption
    records from parsed fabric profile data.

    CRITICAL GUARDRAILS:
    - Fill missing fields on existing DeviceTypeExtension by default
    - Opt-in repair extends only the matching legacy group speed policy
    - InterfaceTemplates: E1/x naming, data-plane ports only (skip management)
    - Breakouts: normalize to lowercase, create only if missing
    - native_speed: derive from primary data-plane port profile
    - uplink_ports: leave null (deprecated)
    """

    # Manufacturer name mapping (DisplayName prefix → Manufacturer name)
    # IMPORTANT: Must match existing seed data manufacturer names to avoid duplicates
    MANUFACTURER_MAP = {
        "Celestica": "Celestica",
        "Dell": "Dell",
        "NVIDIA": "NVIDIA",
        "Edgecore": "Edge-Core",  # Use seed data name "Edge-Core" (migration 0009)
        "Edge-Core": "Edge-Core",
        "Supermicro": "Supermicro",
        "Virtual": "Hedgehog",  # Virtual switches → Hedgehog vendor
        "Hedgehog": "Hedgehog",
    }

    # Port profile name → NetBox interface type mapping (DIET-148)
    # These take precedence over speed-based fallback mapping
    PROFILE_NAME_TO_INTERFACE_TYPE = {
        # 800G profiles
        "OSFP-800G": "800gbase-x-osfp",        # Celestica DS5000 variants (CRITICAL FIX)
        "OSFP-2x400G": "800gbase-x-osfp",     # Dual 400G OSFP (future-proofing)

        # 400G profiles
        "QSFPDD-400G": "400gbase-x-qsfpdd",   # DS4000 variants, Dell Z9332F
        "OSFP-400G": "400gbase-x-osfp",       # Future OSFP 400G variants

        # 100G profiles
        "QSFP28-100G": "100gbase-x-qsfp28",   # DS3000, Dell, Edgecore switches

        # 25G profiles
        "SFP28-25G": "25gbase-x-sfp28",       # DS2000, Dell S5248F, virtual switches

        # 10G profiles
        "SFP28-10G": "10gbase-x-sfpp",        # Management/console ports
        "RJ45-10G": "10gbase-x-sfpp",         # Edgecore DCS203/DS3000 console

        # 2.5G profiles (copper)
        "RJ45-2.5G": "2.5gbase-t",            # Edgecore EPS203 copper ports
    }

    # Speed → NetBox interface type mapping (fallback for unmapped profiles)
    SPEED_TO_INTERFACE_TYPE = {
        800: "800gbase-x-qsfpdd",
        400: "400gbase-x-qsfpdd",
        200: "200gbase-x-qsfp56",
        100: "100gbase-x-qsfp28",
        50: "50gbase-x-sfp56",
        40: "40gbase-x-qsfpp",
        25: "25gbase-x-sfp28",
        10: "10gbase-x-sfpp",
        2.5: "2.5gbase-t",  # Copper (EPS203)
        1: "1000base-x-sfp",
    }

    # Alias profiles: profiles that reference another profile's spec entirely (DIET-148)
    # Format: profile_name → {reference_profile, display_name, manufacturer}
    ALIAS_PROFILES = {
        "supermicro-sse-c4632sb": {
            "reference": "celestica-ds3000",
            "display_name": "Supermicro SSE-C4632SB",
            "manufacturer": "Supermicro",
            "notes": "Electrically identical to Celestica DS3000",
            "source_file": "p_bcm_supermicro_sse_c4632.go",
            "reference_file": "p_bcm_celestica_ds3000.go",
        }
    }

    # Virtual switch profiles (manually defined, cannot be parsed) (DIET-148)
    # These use dynamic Go code (lo.OmitBy) to derive from Dell S5248F-ON
    VIRTUAL_SWITCH_PROFILES = {
        "vs": {
            "display_name": "Virtual Switch",
            "manufacturer": "Hedgehog",
            "model": "vs",
            "ports": {
                # E1/1 through E1/48: SFP28-25G (Dell S5248F-ON base ports)
                # E1/49-56 removed (high-speed uplink ports not supported on VS)
                **{f"E1/{i}": {"profile": "SFP28-25G"} for i in range(1, 49)},
            },
            "port_profiles": {
                "SFP28-25G": {
                    "speed": {
                        "default": "25G",
                        "supported": ["1G", "10G", "25G"]
                    }
                }
            },
            "features": {
                "MCLAG": True,
                "ESLAG": True,
                "Subinterfaces": True,
                "L2VNI": True,
                "L3VNI": True,
                "RoCE": True,
                "ACLs": False,
                "ECMPRoCEQPN": False,
            },
            "notes": "Virtual switch derived from Dell S5248F-ON (E1/1-48 only, no breakouts)",
        },
        "vs-clsp": {
            "display_name": "Virtual Switch CLS+",
            "manufacturer": "Hedgehog",
            "model": "vs-clsp",
            "ports": {
                **{f"E1/{i}": {"profile": "SFP28-25G"} for i in range(1, 49)},
            },
            "port_profiles": {
                "SFP28-25G": {
                    "speed": {
                        "default": "25G",
                        "supported": ["1G", "10G", "25G"]
                    }
                }
            },
            "features": {
                "MCLAG": True,
                "ESLAG": True,
                "Subinterfaces": True,
                "L2VNI": True,
                "L3VNI": True,
                "RoCE": True,
                "ACLs": False,
                "ECMPRoCEQPN": False,
            },
            "notes": "Virtual switch CLS+ derived from Dell S5248F-ON (E1/1-48 only, no breakouts)",
        }
    }

    def extract_manufacturer(self, display_name: str) -> str:
        """
        Extract manufacturer name from DisplayName.

        Args:
            display_name: Profile DisplayName (e.g., "Celestica DS5000")

        Returns:
            Normalized manufacturer name

        Raises:
            ValidationError: If manufacturer cannot be determined
        """
        for prefix, manufacturer in self.MANUFACTURER_MAP.items():
            if display_name.startswith(prefix):
                return manufacturer

        raise ValidationError(f"Unknown manufacturer in DisplayName: {display_name}")

    def derive_native_speed(self, port_profiles: Dict[str, Any]) -> float:
        """
        Derive native_speed from primary data-plane port profile.

        Rules:
        - Use highest speed from Breakout profiles (preferred)
        - Fall back to Speed profiles if no Breakout profiles exist
        - Ignore management/low-speed ports

        Args:
            port_profiles: PortProfiles dict from parsed profile

        Returns:
            Native speed in Gbps (may be float for 2.5G, etc.)

        Raises:
            ValidationError: If no valid port profiles found
        """
        speeds = []

        for profile_name, profile_data in port_profiles.items():
            # Check for Breakout profile (preferred)
            if "breakout" in profile_data:
                breakout = profile_data["breakout"]
                default_mode = breakout.get("default", "")
                if default_mode:
                    # Parse default mode: "1x800G" → 800
                    match = re.match(r'(\d+)x(\d+(?:\.\d+)?)[Gg]', default_mode)
                    if match:
                        speed = float(match.group(2))
                        speeds.append(speed)

            # Check for Speed profile (fallback)
            elif "speed" in profile_data:
                speed_config = profile_data["speed"]
                default_speed = speed_config.get("default", "")
                if default_speed:
                    # Parse speed: "25G" → 25, "2.5G" → 2.5
                    match = re.match(r'(\d+(?:\.\d+)?)[Gg]', default_speed)
                    if match:
                        speed = float(match.group(1))
                        speeds.append(speed)

        if not speeds:
            raise ValidationError("No valid port profiles found to derive native_speed")

        # Return highest speed
        return max(speeds)

    def derive_supported_breakouts(self, port_profiles: Dict[str, Any]) -> List[str]:
        """
        Extract and normalize supported breakout mode strings.

        Args:
            port_profiles: PortProfiles dict from parsed profile

        Returns:
            List of normalized breakout mode strings (e.g., ["1x800g", "2x400g"])
        """
        breakout_modes = set()

        for profile_name, profile_data in port_profiles.items():
            if "breakout" in profile_data:
                breakout = profile_data["breakout"]
                supported = breakout.get("supported", {})

                # Add all supported mode names (already normalized to lowercase by parser)
                for mode_name in supported.keys():
                    breakout_modes.add(mode_name)

        # Return sorted list for consistent ordering
        return sorted(breakout_modes)

    @staticmethod
    def grouped_speed_modes(spec: Dict[str, Any]) -> set[str]:
        """DIET represents a selectable single-lane speed as a 1x mode."""
        return {
            f"1x{speed.lower()}"
            for port in spec.get("ports", {}).values() if "group" in port
            for speed in spec["port_profiles"][port["profile"]]["speed"]["supported"]
            if re.fullmatch(r"[1-9][0-9]*[Gg]", speed)
        }

    def parse_breakout_mode_name(self, mode_name: str) -> Dict[str, int]:
        """
        Parse breakout mode name to extract fields.

        Args:
            mode_name: Breakout mode string (e.g., "4x200g")

        Returns:
            Dict with from_speed, logical_ports, logical_speed

        Examples:
            "1x800g" → {from_speed: 800, logical_ports: 1, logical_speed: 800}
            "4x200g" → {from_speed: 800, logical_ports: 4, logical_speed: 200}
        """
        match = re.match(r'(\d+)x(\d+)[Gg]', mode_name)
        if not match:
            raise ValidationError(f"Invalid breakout mode name: {mode_name}")

        logical_ports = int(match.group(1))
        logical_speed = int(match.group(2))
        from_speed = logical_ports * logical_speed

        return {
            "from_speed": from_speed,
            "logical_ports": logical_ports,
            "logical_speed": logical_speed,
        }

    @transaction.atomic
    def create_or_update_extension(
        self,
        device_type: DeviceType,
        parsed_data: Dict[str, Any],
        *,
        repair_group_speeds: bool = False,
    ) -> DeviceTypeExtension:
        """
        Create or update DeviceTypeExtension with derived fields.

        Fill empty fields only. An explicit upgrade may also extend the
        exact original profile's generated policy with its grouped speeds.

        Args:
            device_type: NetBox DeviceType instance
            parsed_data: Parsed profile data from FabricProfileGoParser

        Returns:
            DeviceTypeExtension instance
        """
        spec = parsed_data["spec"]
        port_profiles = spec.get("port_profiles", {})
        features = spec.get("features", {})

        # Derive values from parsed data
        native_speed = self.derive_native_speed(port_profiles)
        supported_breakouts = self.derive_supported_breakouts(port_profiles)
        mclag_capable = features.get("MCLAG", False)

        # Get or create extension
        ext, created = DeviceTypeExtension.objects.get_or_create(
            device_type=device_type
        )

        # Only update fields that are empty/null/default
        # This preserves user modifications

        # Wiring export uses the source identity, including aliases, even when
        # the local DeviceType has a different slug. Preserve site overrides.
        profile_name = parsed_data.get("object_meta", {}).get("name")
        if profile_name and not ext.hedgehog_profile_name:
            ext.hedgehog_profile_name = profile_name

        # Never broaden an existing allow-list during normal bootstrap. The
        # upgrade option only matches the previous importer's exact output.
        if not ext.supported_breakouts or (
            repair_group_speeds and profile_name and ext.hedgehog_profile_name == profile_name
            and ext.supported_breakouts == supported_breakouts
        ):
            ext.supported_breakouts = sorted(set(supported_breakouts) | self.grouped_speed_modes(spec))

        if ext.native_speed is None:
            # native_speed field is IntegerField, cannot store decimal speeds accurately
            # For decimal speeds (e.g., 2.5G), store None rather than corrupt data
            # The accurate speed info is preserved in supported_breakouts field
            if native_speed == int(native_speed):
                ext.native_speed = int(native_speed)
            else:
                # Decimal speed (2.5G, etc.) - leave as None
                # supported_breakouts field contains accurate speed information
                ext.native_speed = None

        # Boolean: only update if False (default) - don't downgrade True → False
        if not ext.mclag_capable and mclag_capable:
            ext.mclag_capable = True

        # uplink_ports: leave null (deprecated field)
        # Do not set this field

        # hedgehog_roles: leave empty for now (not in minimal spec)
        # Can be added in future enhancement

        ext.save()
        return ext

    def create_interface_templates(
        self,
        device_type: DeviceType,
        parsed_ports: Dict[str, Any],
        port_profiles: Dict[str, Any]
    ) -> None:
        """
        Create InterfaceTemplates from parsed ports.

        Rules:
        - Only create for data-plane ports (skip management ports)
        - Use E1/N naming from fabric
        - Map port profile → NetBox interface type

        Args:
            device_type: NetBox DeviceType instance
            parsed_ports: Ports dict from parsed profile
            port_profiles: PortProfiles dict from parsed profile
        """
        for port_name, port_config in parsed_ports.items():
            # Skip management ports (M1, eth0, mgmt0)
            if port_name.startswith("M") or port_name in ["eth0", "mgmt0"]:
                continue

            # Get port profile
            profile_name = port_config.get("profile")
            if not profile_name or profile_name not in port_profiles:
                continue

            profile = port_profiles[profile_name]

            # DIET-148: Try profile name mapping first (explicit overrides)
            interface_type = self.PROFILE_NAME_TO_INTERFACE_TYPE.get(profile_name)

            # Fallback: Use speed-based mapping (existing logic)
            if not interface_type:
                speed = self._get_port_speed(profile)
                if not speed:
                    continue
                interface_type = self.SPEED_TO_INTERFACE_TYPE.get(speed)
                if not interface_type:
                    # Unknown speed - skip
                    continue

            # Create or update interface template
            InterfaceTemplate.objects.get_or_create(
                device_type=device_type,
                name=port_name,  # Already in E1/N format
                defaults={"type": interface_type}
            )

    def _get_port_speed(self, port_profile: Dict[str, Any]) -> Optional[float]:
        """
        Extract port speed from port profile.

        Args:
            port_profile: Single port profile dict

        Returns:
            Speed in Gbps (may be float for 2.5G, etc.), or None if cannot determine
        """
        # Check Breakout profile
        if "breakout" in port_profile:
            default_mode = port_profile["breakout"].get("default", "")
            if default_mode:
                match = re.match(r'(\d+)x(\d+(?:\.\d+)?)[Gg]', default_mode)
                if match:
                    return float(match.group(2))

        # Check Speed profile
        if "speed" in port_profile:
            default_speed = port_profile["speed"].get("default", "")
            if default_speed:
                match = re.match(r'(\d+(?:\.\d+)?)[Gg]', default_speed)
                if match:
                    return float(match.group(1))

        return None

    def create_breakout_options(self, port_profiles: Dict[str, Any]) -> int:
        """
        Create BreakoutOption records from breakout modes.

        Uses get_or_create() to avoid duplicates.

        Args:
            port_profiles: PortProfiles dict from parsed profile

        Returns:
            Number of new BreakoutOption records created
        """
        created_count = 0

        for profile_name, profile_data in port_profiles.items():
            if "breakout" not in profile_data:
                continue

            breakout = profile_data["breakout"]
            supported = breakout.get("supported", {})

            for mode_name in supported.keys():
                # Parse mode name
                parsed = self.parse_breakout_mode_name(mode_name)

                # Create if doesn't exist
                _, created = BreakoutOption.objects.get_or_create(
                    breakout_id=mode_name,
                    defaults={
                        "from_speed": parsed["from_speed"],
                        "logical_ports": parsed["logical_ports"],
                        "logical_speed": parsed["logical_speed"],
                    }
                )

                if created:
                    created_count += 1

        return created_count

