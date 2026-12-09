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
# New endpoints cannot enter after a round has already started.
C=('10.0.0.3',5000)
server.handle_packet({'type':'join'},C,104.2)
assert len(server.players)==2 and server.sock.sent[-1][0].get('code')=='round_running'
assert server.players[a_id]['kills']==0 and server.players[b_id]['deaths']==0

# First player reaching the kill target ends the round and creates sorted results.
server.players[a_id]['kills']=5
server.update_game(1/30,105)
assert server.room_state=='results'
assert server.last_results[0]['id']==a_id

# Host returns room to lobby; room settings remain available for next match.
server.handle_packet({'type':'next_round','id':a_id},A,106)
assert server.room_state=='lobby'
assert server.room_settings['kill_limit']==5

# Host can transfer leadership; new host can kick a player; kicked player can rejoin.
server.handle_packet({'type':'set_host','id':a_id,'target_id':b_id},A,107)
assert server.host_id==b_id
server.handle_packet({'type':'kick_player','id':b_id,'target_id':a_id},B,108)
assert a_id not in server.players
assert server.host_id==b_id
server.handle_packet({'type':'join'},A,109)
new_id = next(pid for pid in server.players if pid != b_id)
assert server.players[new_id]['slot']==0

# If the host leaves, the earliest remaining player takes over.
server.handle_packet({'type':'leave','id':b_id},B,110)
assert server.host_id==new_id

# A fresh single-player room can begin with time-only rules and ends on time.
server.handle_packet({'type':'leave','id':new_id},A,111)
assert server.host_id is None
server.handle_packet({'type':'join'},A,112)
solo_id = next(iter(server.players))
assert server.players[solo_id]['name']=='Player1'
server.handle_packet({'type':'set_settings','id':solo_id,'time_limit_min':1,'kill_limit':None},A,113)
server.handle_packet({'type':'start_game','id':solo_id},A,114)
assert server.room_state=='playing'
server.update_game(1/30,175)
assert server.room_state=='results'
assert len(server.last_results)==1
# Once everyone leaves, the same server returns to a fresh waiting room.
server.handle_packet({'type':'leave','id':solo_id},A,176)
assert server.room_state=='lobby' and server.host_id is None

print('PASS: join order names, host-only settings/start, rename, round start, kill-limit end, results, next-round lobby, host transfer, kick/rejoin, single-player time-limit end')
