
Find a meaningful, interesting generalization of this theorem or its proof.

\textbf{Theorem}
Fix $d\ge2$, and let $c_d$ be the unique positive real root  of $x^{d}-x^{d-1}-1=0$. Suppose a strictly increasing sequence $\{a_n\}$ of integers satisfy
$$ \liminf_{n \to \infty} a_n^{1/b^n} > 1$$
for some $b>c_d$. Then the infinite sum
$$ S = \sum_{n=1}^\infty \frac{1}{a_n a_{n+1}\cdots a_{n+d-1}} $$
is irrational.

\textbf{Proof}
For two functions $f$ and $g$, we write $f\precsim g$ when there exists some constant $C>0$ satisfying $f\le Cg$. Assume for contradiction that $S=p/q$.  We may assume there is some constant $c>1$ such that $a_n>c^{b^n}$ for all $n$. We set
$$P_n:=\prod_1^n a_i,\quad  S_{n} = \sum_{m=1}^n \frac{1}{a_m a_{m+1}\cdots a_{m+d-1}} .$$
Since $S>S_n$ for all $n$, we have
$$r_{n} := S - S_n=\frac{p}{q}-\frac{*}{P_{n+d-1}} \ge \frac1{qP_{n+d-1}}.$$
Let us define
$$ I_j(n):= \{ k \ge n+1 \mid 2^j a_{n+1}^{d} \le a_k^{d} < 2^{j+1} a_{n+1}^{d} \}, \quad j = 0, 1, 2, \dots $$
so that each $k \in I_j(n)$ satisfies
$$c^{d\cdot b^k}<a_k^d < 2^{j+1} a_{n+1}^d.$$
The cardinality of $I_j(n)$ can be bounded from above as
$$
|I_{j}(n)|\le \max_{k\in I_{j}(n)}k \le \log_{b}\left(\frac{\log_{c}(2^{j+1}a_{n+1}^d)}{d}\right)\precsim \log j+\log\log a_{n+1}.
$$
It follows that
$$ r_{n} < \sum_{k=n+1}^\infty \frac{1}{a_k^{d}} = \sum_{j=0}^\infty \sum_{k \in I_j(n)} \frac{1}{a_k^{d}}
\le
\sum_{j=0}^\infty  \frac{| I_j(n)|}{2^j a_{n+1}^{d}}
\precsim \sum_{j=0}^\infty \frac{\log j+\log\log a_{n+1} }{2^j a_{n+1}^d}\precsim \frac{ \log \log a_{n+1}}{a_{n+1}^{d}}.$$
Combining the lower and the upper bounds for $r_n$ and $r_{n+1}$, we have
\begin{align*}\frac{1}{q P_{n+d-1}} &\le r_{n}= \sum_{j=1}^{d-1}\frac{1}{a_{n+j} \cdots a_{j+n+d-1}} + r_{n+d-1}\\
&\precsim\frac{d-1}{a_{n+1}\cdots a_{n+d}} + \frac{\log\log a_{n+d}}{a_{n+d}^d}\le \frac{\log\log a_{n+d}}{a_{n+1}\cdots a_{n+d}}. \end{align*}
Fix an arbitrarily small $\epsilon>0$. Multiplying both sides by $P_{n+d}$, we obtain that
$$a_{n+d}=P_{n+d}/P_{n+d-1}\precsim P_{n}\log\log a_{n+d}
\precsim P_{n}a_{{n+d}}^\epsilon=P_{n}(P_{n+d}/P_{n+d-1})^\epsilon.$$

It follows that we have $P_{n+d}\precsim P_{n+d-1}P_{n}^{1/(1-\epsilon)}$. The sequence $u_n:=\log_{c} P_n$ satisfies the recursive inequality
$$u_{n+d}\le u_{n+d-1}+\frac1{1-\epsilon} u_{n} + K$$
for some constant $K=K(\epsilon)>0$. For a sufficiently small $\epsilon$, the equation $$x^d=x^{d-1}+\frac{1}{1-\epsilon}$$
has exactly one positive real root $s=s(d,\epsilon)$, slightly larger than $c_d$, and one or zero negative real root, depending on the parity of $d$; moreover, the negative real root, if exists, belong to $(-1,0)$. By choosing a sufficiently small $\epsilon$ satisfying $s=s(d,\epsilon)<b$,  we have that $u_n\precsim s^n$. This contradicts the estimate $\log_c P_n\ge \log_{c} a_{n}\ge b^n$. **QED**
