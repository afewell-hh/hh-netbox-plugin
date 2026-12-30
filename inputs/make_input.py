"""Create the small input only. No reads from generated outputs."""
from pathlib import Path
import yaml
import json
root = Path(__file__).resolve().parent
name = "HGX B300 teaching - rails 1 and 5 proof"
nic = 'Teaching CX8 single 800G OSFP two 400G logical ports'
optic = 'Teaching synthetic OSFP dual DR4 2x400G'
layout = dict(version=1, ports=[dict(cage='cage-0',logical_lane=i) for i in (0,1)],
              cages={'cage-0':dict(breakout_id='2x400g')})
attrs = dict(cage_type='OSFP', medium='SMF', connector='MPO-12', standard='400GBASE-DR4',
             reach_class='DR', lane_count=8, host_serdes_gbps_per_lane=100, breakout_topology='2x400g')
catalog = dict(nic=nic, optic=optic, optic_attributes=attrs, nic_attributes=dict(hnp_nic_cage_map=layout))
(root/'catalog.json').write_text(json.dumps(catalog,indent=2)+'\n')
case = dict(meta=dict(case_id='hgxb300_teaching_proof',name=name,version=1,managed_by='yaml'),
    reference_data=dict(
        manufacturers=[dict(id='nv',name='NVIDIA',slug='nvidia'),dict(id='lab',name='Teaching synthetic',slug='teaching-synthetic')],
        device_types=[
            dict(id='sn5600',manufacturer='nv',model='SN5600',slug='nvidia-sn5600',
                 interface_templates=[dict(name=f'E1/{i}',type='800gbase-x-osfp') for i in range(1,65)]),
            dict(id='compute',manufacturer='lab',model='HGX B300 teaching slice',slug='b300-teaching-slice')],
        device_type_extensions=[dict(id='spectrum',device_type='sn5600',hedgehog_roles=['spine','server-leaf'],
            supported_breakouts=['1x800g','2x400g'],native_speed=800,uplink_ports=32,
            hedgehog_profile_name='nvidia-sn5600',notes='Experimental Cumulus. Only the 64 OSFP positions are modeled.')],
        breakout_options=[dict(id='dual',breakout_id='2x400g',from_speed=800,logical_ports=2,logical_speed=400)],
        module_types=[dict(id='cx8',manufacturer='lab',model=nic),dict(id='media',manufacturer='lab',model=optic)]),
    plan=dict(name=name,status='draft',description='Compatibility proof only. Two hosts, physical adapters 0 and 4 only.'),
    switch_classes=[],switch_port_zones=[],
    server_classes=[dict(server_class_id='compute',quantity=2,gpus_per_server=8,category='gpu',server_device_type='compute')],
    server_nics=[dict(server_class='compute',nic_id=f'scaleout-nic-{a}',module_type='cx8',
        description=f'One-based rail {a+1}, zero-based adapter {a}. Logical ports 0/1 to A/B.') for a in (0,4)],
    server_connections=[])
for port,p in enumerate('ab'):
    fabric=f'scaleout-plane-{p}'
    leaf=fabric+'-leaf'
    spine=fabric+'-spine'
    for key,role in [(leaf,'server-leaf'),(spine,'spine')]:
        case['switch_classes'].append(dict(switch_class_id=key,fabric_name=fabric,fabric_class='managed',
            hedgehog_role=role,device_type_extension='spectrum',topology_mode='spine-leaf',
            **({'uplink_ports_per_switch':0} if role=='spine' else {})))
    for key,kind,ports in [(leaf,'server','1-2'),(leaf,'uplink','33,49'),(spine,'fabric','1')]:
        case['switch_port_zones'].append(dict(switch_class=key,zone_name=kind+'-400',zone_type=kind,
            port_spec=ports,breakout_option='dual',allocation_strategy='sequential',priority=10,
            transceiver_module_type='media'))
    for index,a in enumerate((0,4)):
        case['server_connections'].append(dict(server_class='compute',connection_id=f'rail-{a+1}-plane-{p}',
            connection_name=f'Physical rail {a+1} plane {p.upper()}',nic=f'scaleout-nic-{a}',port_index=port,
            ports_per_connection=1,hedgehog_conn_type='unbundled',distribution='rail-optimized',
            target_zone=leaf+'/server-400',speed=400,rail=index,port_type='data',transceiver_module_type='media'))
(root/'hgxb300_teaching_proof.yaml').write_text(yaml.safe_dump(case,sort_keys=False))
