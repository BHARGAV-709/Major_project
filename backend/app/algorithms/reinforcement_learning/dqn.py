import random
import numpy as np
import torch
import torch.nn as nn
import torch.optim as optim
from typing import List, Dict, Any, Tuple, Optional, Union
from app.workload.job_model import Job
from app.simulation.resource_manager import ClusterResourceState
from app.algorithms.reinforcement_learning.environment import RLSchedulingEnv

class ReplayBuffer:
    def __init__(self, capacity: int = 5000):
        self.buffer = []
        self.capacity = capacity
        self.pos = 0

    def push(self, state, action, reward, next_state, done, next_mask):
        if len(self.buffer) < self.capacity:
            self.buffer.append(None)
        self.buffer[self.pos] = (state, action, reward, next_state, done, next_mask)
        self.pos = (self.pos + 1) % self.capacity

    def sample(self, batch_size: int):
        batch = random.sample(self.buffer, batch_size)
        state, action, reward, next_state, done, next_mask = zip(*batch)
        return (
            np.array(state, dtype=np.float32),
            np.array(action, dtype=np.int64),
            np.array(reward, dtype=np.float32),
            np.array(next_state, dtype=np.float32),
            np.array(done, dtype=np.float32),
            np.array(next_mask, dtype=bool),
        )

    def __len__(self):
        return len(self.buffer)

class DQNNetwork(nn.Module):
    def __init__(self, state_dim: int = 6, action_dim: int = 6, hidden_dim: int = 64):
        super(DQNNetwork, self).__init__()
        self.fc = nn.Sequential(
            nn.Linear(state_dim, hidden_dim),
            nn.ReLU(),
            nn.Linear(hidden_dim, 64),
            nn.ReLU(),
            nn.Linear(64, action_dim)
        )

    def forward(self, x):
        return self.fc(x)

class DQNScheduler:
    """
    Deep Q-Network (DQN) Scheduler using PyTorch.
    Supports both 6D aggregate state ("aggregate") and 40D per-candidate enhanced state ("enhanced"),
    with consistent valid-action masking across exploration, exploitation, target network updates,
    and held-out evaluation.
    """

    def __init__(self, 
                 episodes: int = 100, 
                 batch_size: int = 32, 
                 gamma: float = 0.95, 
                 lr: float = 0.001, 
                 epsilon_start: float = 1.0, 
                 epsilon_min: float = 0.05, 
                 epsilon_decay: float = 0.96,
                 max_action_slots: int = 5,
                 state_mode: str = "aggregate",
                 use_action_masking: bool = True):
        if state_mode not in ("aggregate", "enhanced"):
            raise ValueError(f"Unsupported state_mode: {state_mode}")
        self.episodes = episodes
        self.batch_size = batch_size
        self.gamma = gamma
        self.lr = lr
        self.epsilon = epsilon_start
        self.epsilon_min = epsilon_min
        self.epsilon_decay = epsilon_decay
        self.max_action_slots = max_action_slots
        self.state_mode = state_mode
        self.use_action_masking = use_action_masking
        self.action_dim = max_action_slots + 1
        self.state_dim = 6 if state_mode == "aggregate" else (5 + 7 * max_action_slots)
        hidden_dim = 64 if state_mode == "aggregate" else 128

        self.policy_net = DQNNetwork(state_dim=self.state_dim, action_dim=self.action_dim, hidden_dim=hidden_dim)
        self.target_net = DQNNetwork(state_dim=self.state_dim, action_dim=self.action_dim, hidden_dim=hidden_dim)
        self.target_net.load_state_dict(self.policy_net.state_dict())
        self.target_net.eval()

        self.optimizer = optim.Adam(self.policy_net.parameters(), lr=self.lr)
        self.memory = ReplayBuffer(capacity=10000)

    def select_action(self, state: np.ndarray, evaluate: bool = False, valid_mask: Optional[np.ndarray] = None) -> int:
        if self.use_action_masking and valid_mask is not None:
            valid_indices = np.flatnonzero(valid_mask)
            if len(valid_indices) == 0:
                return self.action_dim - 1
            if not evaluate and np.random.rand() < self.epsilon:
                return int(random.choice(valid_indices.tolist()))
            with torch.no_grad():
                state_tensor = torch.FloatTensor(state).unsqueeze(0)
                q_values = self.policy_net(state_tensor).squeeze(0)
                mask_tensor = torch.as_tensor(valid_mask, dtype=torch.bool)
                masked_q = q_values.masked_fill(~mask_tensor, -1e9)
                return int(torch.argmax(masked_q).item())

        if not evaluate and np.random.rand() < self.epsilon:
            return random.randint(0, self.action_dim - 1)
        with torch.no_grad():
            state_tensor = torch.FloatTensor(state).unsqueeze(0)
            q_values = self.policy_net(state_tensor)
            return int(torch.argmax(q_values).item())

    def evaluate_policy(
        self,
        jobs: List[Job],
        cluster_state: ClusterResourceState,
        max_steps: Optional[int] = None,
    ) -> Tuple[List[Job], float]:
        """
        Deterministic greedy evaluation of the learned DQN policy (epsilon = 0).
        Never substitutes a training schedule for an incomplete test rollout.
        """
        step_limit = max_steps if max_steps is not None else max(500, 20 * len(jobs))
        eval_env = RLSchedulingEnv(
            jobs,
            cluster_state,
            self.max_action_slots,
            state_mode=self.state_mode,
            use_action_masking=self.use_action_masking,
        )
        state = eval_env.reset()
        done = eval_env.is_terminal()
        steps = 0
        total_reward = 0.0
        consecutive_infeasible = 0

        while not done and steps < step_limit:
            steps += 1
            valid_mask = eval_env.get_valid_action_mask() if self.use_action_masking else None
            if valid_mask is not None and not np.any(valid_mask):
                break
            action = self.select_action(state, evaluate=True, valid_mask=valid_mask)

            if not self.use_action_masking:
                if action < self.max_action_slots and action < len(eval_env.simulator.waiting_queue):
                    candidate_job = eval_env.simulator.waiting_queue[action]
                    if not eval_env.simulator.cluster.is_feasible(candidate_job):
                        consecutive_infeasible += 1
                        if consecutive_infeasible >= 3:
                            action = self.max_action_slots
                            consecutive_infeasible = 0
                    else:
                        consecutive_infeasible = 0
                else:
                    consecutive_infeasible = 0

            state, reward, done, _ = eval_env.step(action)
            total_reward += reward

        return eval_env.simulator.completed_jobs, float(total_reward)

    def train(
        self,
        jobs: Union[List[Job], List[List[Job]]],
        cluster_state: ClusterResourceState,
        max_steps: Optional[int] = None,
    ) -> Dict[str, Any]:
        workloads: List[List[Job]] = (
            jobs if (isinstance(jobs, list) and len(jobs) > 0 and isinstance(jobs[0], list)) else [jobs]  # type: ignore[list-item]
        )
        envs = [
            RLSchedulingEnv(
                w,
                cluster_state,
                self.max_action_slots,
                state_mode=self.state_mode,
                use_action_masking=self.use_action_masking,
            )
            for w in workloads
        ]
        max_jobs = max((len(w) for w in workloads), default=0)
        step_limit = max_steps if max_steps is not None else max(500, 20 * max_jobs)
        history = []

        for ep in range(1, self.episodes + 1):
            env = envs[(ep - 1) % len(envs)]
            state = env.reset()
            total_reward = 0.0
            total_loss = 0.0
            losses_count = 0
            done = env.is_terminal()
            step_count = 0

            while not done and step_count < step_limit:
                step_count += 1
                valid_mask = env.get_valid_action_mask() if self.use_action_masking else None
                if valid_mask is not None and not np.any(valid_mask):
                    break
                action = self.select_action(state, evaluate=False, valid_mask=valid_mask)
                next_state, reward, done, _ = env.step(action)
                next_mask = env.get_valid_action_mask() if not done else np.zeros(self.action_dim, dtype=bool)

                self.memory.push(state, action, reward, next_state, done, next_mask)
                state = next_state
                total_reward += reward

                if len(self.memory) >= self.batch_size:
                    b_state, b_action, b_reward, b_next_state, b_done, b_next_mask = self.memory.sample(self.batch_size)

                    t_state = torch.FloatTensor(b_state)
                    t_action = torch.LongTensor(b_action).unsqueeze(1)
                    t_reward = torch.FloatTensor(b_reward).unsqueeze(1)
                    t_next_state = torch.FloatTensor(b_next_state)
                    t_done = torch.FloatTensor(b_done).unsqueeze(1)
                    t_next_mask = torch.BoolTensor(b_next_mask)

                    q_val = self.policy_net(t_state).gather(1, t_action)
                    with torch.no_grad():
                        next_q_all = self.target_net(t_next_state)
                        if self.use_action_masking:
                            has_valid = t_next_mask.any(dim=1, keepdim=True)
                            masked_next_q = next_q_all.masked_fill(~t_next_mask, -1e9)
                            max_next_q = torch.where(has_valid, masked_next_q.max(1)[0].unsqueeze(1), torch.zeros_like(t_reward))
                        else:
                            max_next_q = next_q_all.max(1)[0].unsqueeze(1)
                        target_q = t_reward + (1 - t_done) * self.gamma * max_next_q

                    loss = nn.MSELoss()(q_val, target_q)
                    self.optimizer.zero_grad()
                    loss.backward()
                    nn.utils.clip_grad_norm_(self.policy_net.parameters(), 1.0)
                    self.optimizer.step()

                    total_loss += loss.item()
                    losses_count += 1

            if ep % 5 == 0:
                self.target_net.load_state_dict(self.policy_net.state_dict())

            self.epsilon = max(self.epsilon_min, self.epsilon * self.epsilon_decay)

            completed = env.simulator.completed_jobs
            avg_loss = (total_loss / losses_count) if losses_count > 0 else 0.0
            history.append({
                "episode": ep,
                "workload_idx": (ep - 1) % len(envs),
                "steps": step_count,
                "reward": round(float(total_reward), 2),
                "loss": round(float(avg_loss), 4),
                "epsilon": round(float(self.epsilon), 3),
                "completed": len(completed),
                "rejected": len(env.simulator.rejected_jobs),
            })

        # Evaluate learned greedy policy without ever falling back to training episodes
        eval_completed, eval_reward = self.evaluate_policy(workloads[0], cluster_state, max_steps=max_steps)

        return {
            "history": history,
            "best_completed_jobs": eval_completed,
            "eval_reward": round(float(eval_reward), 2),
        }
