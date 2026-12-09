import json
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server

class FakeSocket:
    def __init__(self): self.sent=[]
    def sendto(self, payload, address): self.sent.append((json.loads(payload.decode()), address))

server.sock = FakeSocket()
server.players = {}
server.bullets = []
server.pending_auth = {}
server.host_id = None
server.room_state = 'lobby'
server.room_settings = {'time_limit_min': None, 'kill_limit': None}
server.last_results = []
server.join_sequence = 0
server.MAX_PLAYERS = 4
server.SERVER_PASSWORD_HASH = b''

A=('10.0.0.1',5000); B=('10.0.0.2',5000); C=('10.0.0.3',5000)
server.handle_packet({'type':'join','name':'ShouldNotBeThis'},A,100.0)
a_id = next(iter(server.players))
assert server.players[a_id]['name']=='Player1'
assert server.host_id==a_id
# Retried UDP JOIN from the same endpoint must not allocate a duplicate player.
server.handle_packet({'type':'join','name':'Retry'},A,100.05)
assert len(server.players)==1
server.handle_packet({'type':'join'},B,100.1)
b_id = next(pid for pid in server.players if pid != a_id)
assert server.players[b_id]['name']=='Player2'
assert server.host_id==a_id

# A non-host cannot change rules or start the game.
server.handle_packet({'type':'set_settings','id':b_id,'time_limit_min':1,'kill_limit':5},B,101)
assert server.room_settings == {'time_limit_min':None,'kill_limit':None}
server.handle_packet({'type':'start_game','id':b_id},B,101)
assert server.room_state=='lobby'

# Player name change and host-selected rules.
server.handle_packet({'type':'name_update','id':b_id,'name':'Alice'},B,102)
assert server.players[b_id]['name']=='Alice'
server.handle_packet({'type':'set_settings','id':a_id,'time_limit_min':1,'kill_limit':5},A,103)
assert server.room_settings == {'time_limit_min':1,'kill_limit':5}
server.handle_packet({'type':'start_game','id':a_id},A,104)
assert server.room_state=='playing'
assert all(player.get('in_game') is True for player in server.players.values())
# A new endpoint enters the room first and waits for explicit confirmation.
C=('10.0.0.3',5000)
old_round_ends_at = server.round_ends_at
server.handle_packet({'type':'join'},C,104.2)
c_id = next(pid for pid in server.players if pid not in (a_id, b_id))
assert len(server.players)==3
assert server.players[c_id]['name']=='Player3'
assert server.room_state=='playing'
assert server.round_ends_at==old_round_ends_at
assert server.players[c_id]['kills']==0 and server.players[c_id]['deaths']==0
assert server.players[c_id]['in_game'] is False
live_state = server.snapshot(110)
assert abs(live_state['remaining_seconds'] - 54.0) < 1e-6
assert any(q['id']==c_id and q['in_game'] is False for q in live_state['players'])
assert all(q['in_game'] is True for q in live_state['players'] if q['id'] in (a_id,b_id))
# The newcomer edits their name in the room before pressing Join Game.
server.handle_packet({'type':'name_update','id':c_id,'name':'LatePlayer'},C,110.1)
assert server.players[c_id]['name']=='LatePlayer'
server.handle_packet({'type':'join_game','id':c_id,'name':'LatePlayer'},C,110.2)
assert server.players[c_id]['in_game'] is True
assert server.players[c_id]['invulnerable_until'] >= 113.2
assert server.round_ends_at==old_round_ends_at
assert server.players[a_id]['kills']==0 and server.players[b_id]['deaths']==0

# First player reaching the kill target ends the round and creates sorted results.
server.players[a_id]['kills']=5
server.update_game(1/30,111)
assert server.room_state=='results'
assert server.last_results[0]['id']==a_id

# A new player may also enter during the results screen and will be present next round.
D=('10.0.0.4',5000)
server.handle_packet({'type':'join'},D,111.1)
d_id = next(pid for pid in server.players if pid not in (a_id, b_id, c_id))
assert server.room_state=='results'
assert len(server.players)==4
assert server.players[d_id]['name']=='Player4'
assert server.players[d_id]['kills']==0 and server.players[d_id]['deaths']==0

# Host returns room to lobby; room settings remain available for next match.
server.handle_packet({'type':'next_round','id':a_id},A,112)
assert server.room_state=='lobby'
assert server.room_settings['kill_limit']==5
# A player still waiting in the room joins the next round when the host starts it.
server.handle_packet({'type':'start_game','id':a_id},A,113)
assert server.room_state=='playing'
assert all(player.get('in_game') is True for player in server.players.values())
server.players[a_id]['kills']=5
server.update_game(1/30,114)
assert server.room_state=='results'

# Host can transfer leadership; new host can kick a player; kicked player can rejoin.
server.handle_packet({'type':'set_host','id':a_id,'target_id':b_id},A,115)
assert server.host_id==b_id
server.handle_packet({'type':'kick_player','id':b_id,'target_id':a_id},B,116)
assert a_id not in server.players
assert server.host_id==b_id
server.handle_packet({'type':'join'},A,117)
new_id = next(pid for pid in server.players if pid not in (b_id, c_id, d_id))
assert server.players[new_id]['slot']==0

# If the host leaves, the earliest remaining player takes over.
server.handle_packet({'type':'leave','id':b_id},B,118)
assert server.host_id==c_id
server.handle_packet({'type':'leave','id':c_id},C,119)
assert server.host_id==d_id
server.handle_packet({'type':'leave','id':d_id},D,120)
assert server.host_id==new_id

# A fresh single-player room can begin with time-only rules and ends on time.
server.handle_packet({'type':'leave','id':new_id},A,121)
assert server.host_id is None
server.handle_packet({'type':'join'},A,122)
solo_id = next(iter(server.players))
assert server.players[solo_id]['name']=='Player1'
server.handle_packet({'type':'set_settings','id':solo_id,'time_limit_min':1,'kill_limit':None},A,123)
server.handle_packet({'type':'start_game','id':solo_id},A,124)
assert server.room_state=='playing'
server.update_game(1/30,185)
assert server.room_state=='results'
assert len(server.last_results)==1
# Once everyone leaves, the same server returns to a fresh waiting room.
server.handle_packet({'type':'leave','id':solo_id},A,186)
assert server.room_state=='lobby' and server.host_id is None

print('PASS: join order, host controls, rename in room, late joiner waits for explicit join, active player status, 3-second spawn protection, preserved timer/rules, results-screen wait, next-round activation, host transfer, kick/rejoin')
